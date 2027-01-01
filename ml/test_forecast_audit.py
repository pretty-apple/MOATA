"""저장소 루트에서: python -m unittest discover -s ml -p test_forecast_audit.py

아래 숫자는 계산을 확인하려고 지어낸 것이라 성능 근거가 아니다. REAL 표시도 구분을 시험하려고 붙였다.
"""

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from forecast_audit import CHECK_ONLY, HEADERS, INPUT_TIMES, ROWS, RUNS, SESSIONS, audit, is_local, main, read_database
from forecast_evaluation import STEP, evaluate, first_start, when

INPUT = {"source": "OPERATOR", "source_event_id": "p1", "revision": 0}


def at(clock):
    return f"2026-12-01T{clock}+00:00"


def header(clock, exits=12, status="OK", source="EXAMPLE", **extra):
    first = first_start(when(at(clock)))
    rows = [
        {"start_at": (first + i * STEP).isoformat(), "origin": o, "status": "OK", "exits": exits, "taxi_people": 0, "parties": []}
        for i in range(3) for o in ("G1", "G2")
    ]
    return {
        "source": source, "forecast_id": f"f{clock}", "event_venue_id": "V", "model_version": "demand-1",
        "as_of": at(clock), "issued_at": at(clock), "status": status, "rows": rows if status == "OK" else [], **extra,
    }


def run(clock, end="12:00:00", version="pitch-1", **extra):
    return {
        "forecast_id": f"f{clock}", "as_of": at(clock), "model_version": "demand-1", "inputs": [INPUT], "elapsed_ms": 40,
        "events": [{
            "event_id": "E", "method": "PITCH", "end_model_version": version,
            "predicted_end_at": end and at(end), "status": "OK" if end else "UNKNOWN",
        }],
        **extra,
    }


def outcome(name="end", kind="END", source="OPERATOR", seen="12:06:00", **payload):
    return {
        "schema_version": 1, "source": source, "source_event_id": name, "event_session_id": "E", "kind": kind, "revision": 0,
        "op": "UPSERT", "observed_at": at(seen), "received_at": at(seen), "payload": payload or {"confirmed_end_at": at("12:05:00")},
    }


def data(source="EXAMPLE", **extra):
    """11:45~11:49 다섯 번 중 11:47과 11:49는 나오지 않았고 11:46은 미상이다."""
    return {
        "dataset": source, "evaluated_at": at("13:00:00"),
        "models": {
            "demand-1": {"game_ids": ["old"], "data_until": "2026-11-01T00:00:00Z"},
            "pitch-1": {"game_ids": ["old"], "data_until": "2026-11-01T00:00:00Z"},
        },
        "origins": {"V": ["G1", "G2"]},
        "events": [{"source": source, "event_id": "E", "game_id": "g1", "event_venue_id": "V"}],
        "expected_runs": [{"event_id": "E", "from": at("11:45:00"), "until": at("11:50:00")}],
        "actuals": [{
            "source": source, "game_id": "g1", "event_venue_id": "V", "start_at": at("12:00:00"), "origin": "G1",
            "exits": 10, "taxi_people": None,
            "parties": [{"first_call_id": "CALL-PRIVATE", "first_requested_at": at("11:50:00"), "size": 2}],
            "basis": {"exits": "MEASURED", "taxi_people": None, "parties": "MEASURED"},
        }],
        "demand_forecasts": [
            header("11:45:00", source=source), header("11:46:00", status="UNKNOWN", source=source),
            header("11:48:00", source=source),
        ],
        "runs": [run("11:45:00"), run("11:46:00", None), run("11:48:00")],
        "outcomes": [outcome()],
        "input_times": [
            {**INPUT, "observed_at": at("11:44:00"), "received_at": at("11:44:05"), "ingested_at": at("11:44:06")},
        ],
        **extra,
    }


def check(**extra):
    return audit(data(**extra), example=True)


def lead(report, version="pitch-1"):
    return report["end_models"][version]["MEASURED"]["LEAD_10_20"]


class AccuracyTest(unittest.TestCase):
    def test_300_seconds_is_within_five_minutes(self):
        report = audit(data("REAL"))
        got = lead(report)
        self.assertEqual([got["samples"], got["within_5min_rate"], got["mae_seconds"], got["bias_seconds"]], [2, 1, 300, -300])
        self.assertTrue(report["performance_evidence"])

    def test_301_seconds_is_not(self):
        self.assertEqual(lead(check(runs=[run("11:45:00", "11:59:59")]))["within_5min_rate"], 0)

    def test_demand_is_scored_by_origin(self):
        demand = check()["demand_models"]["demand-1"]["MEASURED"]
        self.assertEqual([demand["exits"][k] for k in ("samples", "mae")], [2, 2])
        self.assertEqual(demand["exits"]["by_origin"]["G1"]["mae"], 2)
        self.assertEqual(demand["party_teams"]["bias"], -1)

    def test_unknown_actual_is_not_zero(self):
        demand = check()["demand_models"]["demand-1"]
        self.assertEqual(demand["cells_without_actual"]["taxi_people"], 1)
        taxi = demand["MEASURED"]["taxi_people"]
        self.assertEqual([taxi["status"], taxi["samples"], taxi["mae"]], ["NOT_EVALUATED", 0, None])

    def test_models_are_scored_apart(self):
        report = check(runs=[run("11:45:00"), run("11:46:00", None), run("11:48:00", "12:15:00", "SCHEDULE")])
        self.assertEqual([lead(report, v)["mae_seconds"] for v in ("pitch-1", "SCHEDULE")], [300, 600])
        self.assertEqual(report["end_models"]["pitch-1"]["forecasts"], 2)

    def test_missing_model_information_is_reported(self):
        models = {"demand-1": data()["models"]["demand-1"]}
        report = check(models=models)
        self.assertEqual(report["end_models"]["pitch-1"], {"status": "MODEL_META_MISSING", "forecasts": 3})
        self.assertEqual(report["demand_models"]["demand-1"]["status"], "ACCEPTED")

    def test_rejected_model_does_not_stop_the_others(self):
        models = {**data()["models"], "pitch-1": {"game_ids": [], "data_until": at("11:45:01")}}
        report = check(models=models)
        self.assertEqual(report["end_models"]["pitch-1"]["reason"], "TRAINING_FROM_FUTURE")
        self.assertEqual(report["demand_models"]["demand-1"]["status"], "ACCEPTED")

    def test_future_input_blocks_both_paths(self):
        known, lost = data()["input_times"][0], {**INPUT, "source_event_id": "lost"}
        cases = {
            "stored late": ({"ingested_at": at("11:45:01")}, [INPUT]),
            "received late": ({"received_at": at("11:45:01")}, [INPUT]),
            "observed late": ({"observed_at": at("11:45:01")}, [INPUT]),
            "with a lost input": ({"ingested_at": at("11:45:01")}, [INPUT, lost]),
            "observation time unknown": ({"observed_at": None, "ingested_at": at("11:45:01")}, [INPUT]),
        }
        for name, (change, inputs) in cases.items():
            with self.subTest(name):
                report = check(input_times=[{**known, **change}], runs=[run("11:45:00", inputs=inputs)])
                for model in (report["end_models"]["pitch-1"], report["demand_models"]["demand-1"]):
                    self.assertEqual([model["status"], model["reason"]], ["REJECTED", "INPUT_FROM_FUTURE"])
                self.assertEqual(report["links"]["forecasts_with_future_input"], 1)

    def test_lost_input_alone_is_only_unverified(self):
        report = check(runs=[run("11:45:00", inputs=[INPUT, {**INPUT, "source_event_id": "lost"}])])
        model = report["end_models"]["pitch-1"]
        self.assertEqual([model["status"], model["input_time_unverified"]], ["ACCEPTED", 1])

    def test_training_game_of_one_model_is_scored_only_for_the_other(self):
        base = data()
        models = {
            "pitch-2": base["models"]["pitch-1"],
            **{name: {**base["models"][name], "game_ids": ["g2"]} for name in ("pitch-1", "demand-1")},
        }
        other = run("11:48:00", "12:10:00", "pitch-2")
        other["events"][0]["event_id"] = "E2"
        report = check(
            models=models,
            events=[*base["events"], {**base["events"][0], "event_id": "E2", "game_id": "g2"}],
            runs=[run("11:45:00"), other],
            outcomes=[outcome(), {**outcome("end2"), "event_session_id": "E2"}],
            actuals=[*base["actuals"], {**base["actuals"][0], "game_id": "g2", "start_at": at("12:30:00"), "parties": None}],
        )
        self.assertEqual([lead(report, v)["samples"] for v in ("pitch-1", "pitch-2")], [1, 1])
        self.assertEqual(report["demand_models"]["demand-1"]["MEASURED"]["exits"]["samples"], 2)

    def test_forecast_of_its_own_training_game_is_rejected(self):
        models = {name: {**model, "game_ids": ["g1"]} for name, model in data()["models"].items()}
        report = check(models=models)
        for model in (report["end_models"]["pitch-1"], report["demand_models"]["demand-1"]):
            self.assertEqual(model["reason"], "GAME_IN_TRAINING")

    def test_input_times(self):
        report = check()
        self.assertEqual(report["end_models"]["pitch-1"]["input_time_unverified"], 0)
        self.assertEqual(report["demand_models"]["demand-1"]["input_time_unverified"], 3)
        report = check(input_times=[])
        self.assertEqual(report["end_models"]["pitch-1"]["input_time_unverified"], 3)
        self.assertEqual(report["links"]["inputs_not_found"], 3)

    def test_first_issued_duplicate_is_used(self):
        again = header("11:45:00", forecast_id="again", model_version="demand-2", issued_at=at("11:45:09"))
        runs = [run("11:45:00"), run("11:45:00", "12:30:00", forecast_id="again", model_version="demand-2")]
        report = check(demand_forecasts=[again, header("11:45:00")], runs=runs)
        self.assertEqual([lead(report)["samples"], lead(report)["mae_seconds"]], [1, 300])
        self.assertEqual(report["links"]["duplicates_skipped"], 1)

    def test_replay_forecasts_are_left_out_of_accuracy_only(self):
        forecasts = [header("11:45:00", source="REAL", replay_id="r1"), header("11:48:00", source="REAL")]
        report = audit(data("REAL", demand_forecasts=forecasts, runs=[run("11:45:00"), run("11:48:00")]))
        self.assertEqual(lead(report)["samples"], 1)
        self.assertEqual(report["links"]["replay_forecasts_excluded"], 1)
        self.assertEqual(report["monitoring"]["runs"]["unissued"], 3)


class ActualEndTest(unittest.TestCase):
    def test_operator_wins_over_a_newer_source(self):
        other = outcome("x", source="ELSE", seen="12:30:00", confirmed_end_at=at("12:20:00"))
        self.assertEqual(lead(check(outcomes=[other, outcome()]))["mae_seconds"], 300)

    def test_no_usable_end_means_not_evaluated(self):
        cases = {
            "none": [],
            "null": [outcome(confirmed_end_at=None)],
            "after observation": [outcome(confirmed_end_at=at("12:06:01"))],
            "plan only": [outcome(kind="SHOW_PLAN")],
            "withdrawn": [{**outcome(), "op": "CANCEL"}],
            "cancelled": [outcome(), outcome("show", "SHOW", status="CANCELLED")],
            "cancelled before an attendance-only record": [
                outcome(), outcome("show", "SHOW", seen="12:01:00", status="CANCELLED"),
                outcome("crowd", "SHOW", seen="12:02:00", attendance=100),
            ],
        }
        for name, outcomes in cases.items():
            with self.subTest(name):
                report = check(outcomes=outcomes)
                got = lead(report)
                self.assertEqual([got["status"], got["mae_seconds"], got["within_5min_rate"]], ["NOT_EVALUATED", None, None])
                self.assertEqual(report["end_models"]["pitch-1"]["events_without_actual"], 1)


class MonitoringTest(unittest.TestCase):
    def test_unissued_and_unknown_are_counted_apart(self):
        report = check()["monitoring"]
        self.assertEqual([report["runs"][k] for k in ("expected", "unissued", "unknown", "missing_rate")], [5, 2, 1, 0.6])
        self.assertEqual([(g["from"], g["minutes"]) for g in report["runs"]["gaps"]], [(at("11:47:00"), 1), (at("11:49:00"), 1)])
        self.assertEqual(
            report["end_by_event"]["E"],
            {"expected": 5, "cancelled": 0, "unissued": 2, "not_recorded": 0, "unknown": 1, "missing_rate": 0.6},
        )

    def test_cancelled_is_not_missing_and_does_not_reject_the_model(self):
        cancelled = run("11:46:00", None)
        cancelled["events"][0]["status"] = "CANCELLED"
        report = check(runs=[run("11:45:00"), cancelled, run("11:48:00")])
        self.assertEqual(
            report["monitoring"]["end_by_event"]["E"],
            {"expected": 5, "cancelled": 1, "unissued": 2, "not_recorded": 0, "unknown": 0, "missing_rate": 0.5},
        )
        self.assertEqual(report["end_models"]["pitch-1"]["status"], "ACCEPTED")
        self.assertEqual([lead(report)["samples"], report["links"]["cancelled_forecasts"]], [2, 1])

        only = [{"event_id": "E", "from": at("11:46:00"), "until": at("11:47:00")}]
        ends = check(runs=[cancelled], expected_runs=only)["monitoring"]["end_by_event"]["E"]
        self.assertEqual([ends[k] for k in ("expected", "cancelled", "unknown", "missing_rate")], [1, 1, 0, None])

    def test_unknown_row_makes_the_run_partly_unknown(self):
        forecast = header("11:45:00")
        forecast["rows"][0].update(status="UNKNOWN", exits=None, taxi_people=None, parties=None)
        runs = check(demand_forecasts=[forecast], runs=[])["monitoring"]["runs"]
        self.assertEqual([runs["unknown"], runs["partly_unknown"]], [0, 1])

    def test_forecast_without_run_is_not_recorded(self):
        report = check(runs=[])
        self.assertEqual(report["monitoring"]["end_by_event"]["E"]["not_recorded"], 3)
        self.assertEqual(report["links"]["forecasts_without_run"], 3)
        self.assertEqual(report["end_models"], {})

    def test_gaps_are_joined(self):
        gaps = check(demand_forecasts=[header("11:45:00")], runs=[])["monitoring"]["runs"]["gaps"]
        self.assertEqual(gaps, [{"event_venue_id": "V", "from": at("11:46:00"), "minutes": 4}])

    def test_minutes_not_due_yet_are_not_missing(self):
        report = check(evaluated_at=at("11:48:30"), outcomes=[], actuals=[])["monitoring"]["runs"]
        self.assertEqual([report[k] for k in ("expected", "not_due", "unissued")], [2, 3, 0])

    def test_late_issue(self):
        forecasts = [header("11:45:00", issued_at=at("11:47:00")), header("11:46:00", issued_at=at("11:48:01"))]
        delay = check(demand_forecasts=forecasts, runs=[run("11:45:00")])["monitoring"]
        self.assertEqual(delay["issue_delay_seconds"], {"samples": 2, "p95": 121, "max": 121, "late_over": 120, "late": 1})
        self.assertEqual(delay["elapsed_ms"], {"samples": 1, "p95": 40, "max": 40})

    def test_forecast_issued_after_evaluation_does_not_count(self):
        late = header("11:45:00", issued_at=at("11:50:00"))
        report = check(
            evaluated_at=at("11:47:00"), demand_forecasts=[late], runs=[run("11:45:00")], outcomes=[], actuals=[],
        )
        runs = report["monitoring"]["runs"]
        self.assertEqual([runs[k] for k in ("expected", "unissued", "outside_plan")], [1, 1, 0])
        self.assertEqual(report["monitoring"]["issue_delay_seconds"]["samples"], 0)
        self.assertEqual(report["monitoring"]["elapsed_ms"]["samples"], 0)
        self.assertEqual([report["end_models"], report["demand_models"]], [{}, {}])
        self.assertEqual(report["links"]["issued_after_evaluation"], 1)

    def test_collection_delay(self):
        slow = {**data()["input_times"][0], "observed_at": at("11:40:00"), "received_at": at("11:44:00")}
        report = check(input_times=[slow, {**slow, "source_event_id": "unused", "observed_at": at("11:00:00")}])["monitoring"]
        self.assertEqual(report["collection_delay_seconds"], {
            "observed_to_received": {"samples": 1, "p95": 240, "max": 240},
            "received_to_stored": {"samples": 1, "p95": 6, "max": 6},
        })
        self.assertEqual(report["issue_delay_seconds"]["max"], 0)

    def test_storage_after_evaluation_is_a_future_input_but_not_a_delay(self):
        late = {**data()["input_times"][0], "received_at": at("11:44:00"), "ingested_at": at("12:00:00")}
        report = check(
            evaluated_at=at("11:47:00"), demand_forecasts=[header("11:45:00")], runs=[run("11:45:00")],
            input_times=[late], outcomes=[], actuals=[],
        )
        delay = report["monitoring"]["collection_delay_seconds"]
        self.assertEqual(delay["received_to_stored"], {"samples": 0, "p95": None, "max": None})
        self.assertEqual(delay["observed_to_received"]["samples"], 1)
        self.assertEqual(report["end_models"]["pitch-1"]["reason"], "INPUT_FROM_FUTURE")

    def test_nothing_issued(self):
        report = check(demand_forecasts=[], runs=[])
        self.assertEqual(report["monitoring"]["runs"]["missing_rate"], 1)
        self.assertEqual(report["monitoring"]["issue_delay_seconds"]["max"], None)
        self.assertEqual([report["end_models"], report["demand_models"]], [{}, {}])


class InputTest(unittest.TestCase):
    def test_rejected_inputs(self):
        event = data()["events"][0]
        cases = {
            "SOURCE_MIXED": {"actuals": [{**data()["actuals"][0], "source": "REAL"}]},
            "ACTUAL_FROM_FUTURE": {"evaluated_at": at("12:04:59"), "outcomes": []},
            "OBSERVATION_FROM_FUTURE": {"evaluated_at": at("12:05:30")},
            "OBSERVATION_DUPLICATE": {"outcomes": [outcome(), outcome()]},
            "END_NOT_FROM_OBSERVATION": {"events": [{**event, "actual_end_at": at("12:05:00")}]},
            "GAME_UNKNOWN": {"actuals": [{**data()["actuals"][0], "game_id": "g9", "start_at": at("12:30:00")}]},
            "RUN_WITHOUT_FORECAST":{"runs": [run("11:47:00")]},
            "RUN_MISMATCH": {"runs": [run("11:45:00", as_of=at("11:46:00"))]},
            "PLAN_INVALID": {"expected_runs": [{"event_id": "E", "from": at("11:45:30"), "until": at("11:50:00")}]},
            "EVENT_UNKNOWN": {"expected_runs": [{"event_id": "X", "from": at("11:45:00"), "until": at("11:50:00")}]},
        }
        for code, extra in cases.items():
            with self.subTest(code), self.assertRaises(ValueError) as caught:
                check(**extra)
            self.assertEqual(str(caught.exception), code)

    def test_party_requested_after_evaluation_is_rejected(self):
        def cell(requested):
            party = {"first_call_id": "c1", "first_requested_at": at(requested), "size": 2}
            return {**data("REAL")["actuals"][0], "exits": None, "parties": [party]}

        known = {"evaluated_at": at("12:05:00"), "outcomes": []}
        with self.assertRaisesRegex(ValueError, "ACTUAL_FROM_FUTURE"):
            audit(data("REAL", actuals=[cell("12:06:00")], **known))
        self.assertTrue(audit(data("REAL", actuals=[cell("12:04:59")], **known))["performance_evidence"])

    def test_repeated_input_key_is_rejected_in_any_order(self):
        good = data()["input_times"][0]
        late = {**good, "ingested_at": at("11:45:01")}
        for times in ([late, good], [good, late]):
            with self.assertRaisesRegex(ValueError, "INPUT_TIME_DUPLICATE"):
                check(input_times=times)

    def test_every_evaluator_call_names_a_model(self):
        with mock.patch("forecast_audit.evaluate", wraps=evaluate) as called:
            report = check()
        versions = [call.args[0]["model"]["version"] for call in called.call_args_list]
        self.assertEqual(versions, [CHECK_ONLY, "pitch-1", "demand-1"])
        self.assertTrue(CHECK_ONLY.strip())
        self.assertNotIn(CHECK_ONLY, json.dumps(report))

    def test_real_mode_rejects_examples_and_replays(self):
        replay = data("REAL")
        replay["events"][0]["replay_id"] = "r1"
        for raw, code in ((data(), "EXAMPLE_MODE_MISMATCH"), (replay, "SOURCE_MIXED")):
            with self.subTest(code), self.assertRaisesRegex(ValueError, code):
                audit(raw)


class DatabaseTest(unittest.TestCase):
    """SQL은 실행하지 않는다. 조회 결과를 평가 입력으로 바꾸는 부분만 본다."""

    def setUp(self):
        full = data("REAL")
        self.meta = {k: full[k] for k in ("dataset", "models", "origins", "events", "expected_runs", "actuals")}
        rows = []
        for forecast in full["demand_forecasts"]:
            del forecast["source"]
            rows += [{"forecast_id": forecast["forecast_id"], **r, "start_at": when(r["start_at"])} for r in forecast.pop("rows")]
            forecast.update(as_of=when(forecast["as_of"]), issued_at=when(forecast["issued_at"]), replay_id=None)
        runs = [{**r, "as_of": when(r["as_of"])} for r in full["runs"]]
        times = [{k: when(v) if k.endswith("_at") else v for k, v in t.items()} for t in full["input_times"]]
        self.found = {
            SESSIONS: [{"event_id": "E", "event_venue_id": "V", "replay_id": None}],
            HEADERS: full["demand_forecasts"], ROWS: rows, RUNS: runs, INPUT_TIMES: times,
        }
        self.calls = {}

    def read(self):
        def query(sql, values):
            self.calls[sql] = values
            return self.found[sql]

        now = datetime(2026, 12, 1, 22, 0, tzinfo=timezone(timedelta(hours=9)))
        return read_database(self.meta, query, lambda event_id: [outcome(), outcome("p", "PITCH", inning=9)], now)

    def test_same_result_as_the_file(self):
        self.assertEqual(audit(json.loads(json.dumps(self.read()))), audit(data("REAL")))
        self.assertEqual(self.calls[HEADERS], (["V"], when(at("11:45:00")), when(at("11:50:00"))))

    def test_rejected(self):
        def change(**extra):
            self.meta.update(extra)

        cases = {
            "DATABASE_NEEDS_REAL": lambda: change(dataset="EXAMPLE"),
            "META_HAS_DATABASE_FIELDS": lambda: change(runs=[]),
            "PLAN_INVALID": lambda: change(expected_runs=[]),
            "EVENT_UNKNOWN": lambda: self.found.update({SESSIONS: []}),
            "EVENT_VENUE_MISMATCH": lambda: self.found[SESSIONS][0].update(event_venue_id="W"),
        }
        for code, prepare in cases.items():
            self.setUp()
            prepare()
            with self.subTest(code), self.assertRaisesRegex(ValueError, code):
                self.read()

    def test_replay_event_is_rejected(self):
        self.found[SESSIONS][0]["replay_id"] = "r1"
        with self.assertRaisesRegex(ValueError, "SOURCE_MIXED"):
            audit(self.read())

    def test_performance_evidence_needs_real_evaluated_data(self):
        self.assertTrue(audit(self.read())["performance_evidence"])
        estimated = {**data("REAL")["actuals"][0], "basis": {"exits": "ESTIMATED", "taxi_people": None, "parties": "ESTIMATED"}}
        for extra in (
            {"warnings": ["LOCAL_DATABASE"]}, {"models": {}}, {"demand_forecasts": [], "runs": []},
            {"outcomes": [], "actuals": []}, {"outcomes": [], "actuals": [estimated]},
        ):
            with self.subTest(extra):
                self.assertFalse(audit({**self.read(), **extra})["performance_evidence"])

    def test_local_server(self):
        local = [
            ("localhost", "127.0.0.1"), ("postgres", "172.18.0.2"), ("::1", "::1"), ("/tmp", ""), ("", ""),
            ("db.example.com", "127.0.0.1"),
        ]
        for host, address in local:
            with self.subTest(host=host):
                self.assertTrue(is_local(host, address))
        for host, address in (("db.example.com", "10.0.1.5"), ("db.example.com", ""), ("10.0.1.5", "10.0.1.5")):
            with self.subTest(host=host, address=address):
                self.assertFalse(is_local(host, address))

    def test_revision_is_read_as_bigint(self):
        self.assertIn("(i->>'revision')::bigint", INPUT_TIMES)
        big = {**INPUT, "revision": 2**31}
        self.found[INPUT_TIMES][0].update(big)
        for row in self.found[RUNS]:
            row["inputs"] = [big]
        self.assertEqual(audit(self.read())["links"]["inputs_not_found"], 0)


class CliTest(unittest.TestCase):
    def call(self, raw, *flags):
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "input.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main([str(path), *flags])
        return code, out.getvalue(), err.getvalue()

    def test_exit_codes(self):
        no_models = data(models={})
        broken = data()
        del broken["runs"]
        for raw, flags, expected in (
            (data(), ["--example"], 0), (data("REAL"), [], 0), (no_models, ["--example"], 1),
            (data(), [], 2), (data("REAL"), ["--example"], 2), (broken, ["--example"], 2),
        ):
            with self.subTest(dataset=raw["dataset"], flags=flags, expected=expected):
                self.assertEqual(self.call(raw, *flags)[0], expected)

    def test_call_ids_are_not_printed(self):
        code, out, _ = self.call(data(), "--example", "--full")
        self.assertEqual(code, 0)
        self.assertIn("report", json.loads(out)["end_models"]["pitch-1"])
        self.assertNotIn("CALL-PRIVATE", out)


if __name__ == "__main__":
    unittest.main()
