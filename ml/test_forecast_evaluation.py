"""저장소 루트에서: python -m unittest discover -s ml -p test_forecast_evaluation.py

아래 숫자는 계산을 확인하려고 지어낸 것이라 성능 근거가 아니다.
"""

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from forecast_evaluation import evaluate, first_start, main

BASE = datetime(2026, 12, 1, 11, 5, tzinfo=timezone.utc)  # 한국 20시 05분
END = 1200  # 경기 종료는 BASE 20분 뒤


def at(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat()


def event(name="g1", basis="MEASURED", **extra):
    return {
        "source": "EXAMPLE", "event_id": name, "game_id": name, "event_venue_id": "V",
        "actual_end_at": at(END), "end_basis": basis, **extra,
    }


def end(as_of, error=0, name="g1", **extra):
    """error가 None이면 미상."""
    return {
        "source": "EXAMPLE", "event_id": name, "model_version": "m1", "as_of": at(as_of), "issued_at": at(as_of),
        "status": "UNKNOWN" if error is None else "OK", "method": "MODEL",
        "predicted_end_at": None if error is None else at(END + error), **extra,
    }


def row(start, origin, exits=0, taxi=0, sizes=(), name=""):
    parties = [{"id": f"{name}-{start}-{origin}-{i}", "size": s, "pool": False} for i, s in enumerate(sizes)]
    return {
        "start_at": at(start), "origin": origin, "status": "OK",
        "exits": exits, "taxi_people": taxi, "parties": parties,
    }


def unknown_row(start, origin):
    return {
        "start_at": at(start), "origin": origin, "status": "UNKNOWN",
        "exits": None, "taxi_people": None, "parties": None,
    }


def demand(as_of, first=600, replace=(), status="OK", **extra):
    """격자 2개 × 3구간. replace에 준 행만 0이 아닌 값으로 바꾼다."""
    rows = {(at(first + i * 300), o): row(first + i * 300, o) for i in range(3) for o in ("G1", "G2")}
    rows.update({(r["start_at"], r["origin"]): r for r in replace})
    return {
        "source": "EXAMPLE", "forecast_id": f"f{as_of}", "event_venue_id": "V", "model_version": "m1",
        "as_of": at(as_of), "issued_at": at(as_of), "status": status,
        "rows": list(rows.values()) if status == "OK" else [], **extra,
    }


def actual(start=600, origin="G1", exits=0, taxi=0, calls=(), basis="MEASURED", game="g1"):
    """calls는 (최초 호출 시각, 인원)."""
    return {
        "source": "EXAMPLE", "game_id": game, "event_venue_id": "V", "start_at": at(start), "origin": origin,
        "exits": exits, "taxi_people": taxi,
        "parties": [
            {"first_call_id": f"{start}-{origin}-{i}", "first_requested_at": at(t), "size": s}
            for i, (t, s) in enumerate(calls)
        ],
        "basis": {"exits": basis, "taxi_people": basis, "parties": basis},
    }


def data(**extra):
    return {
        "dataset": "EXAMPLE",
        "model": {"version": "m1", "game_ids": ["old"], "data_until": at(-86400)},
        "origins": {"V": ["G1", "G2"]},
        "events": [event()], "end_forecasts": [], "demand_forecasts": [], "actuals": [], **extra,
    }


def run(**extra):
    return evaluate(data(**extra), example=True)


class EndTest(unittest.TestCase):
    def test_300_seconds_is_a_hit_without_rounding(self):
        lead = run(end_forecasts=[end(0, 300), end(60, -300), end(120, 300.4)])["end"]["MEASURED"]["LEAD_10_20"]
        self.assertAlmostEqual(lead["hit_rate"], 2 / 3)
        self.assertAlmostEqual(lead["mae"], 900.4 / 3)
        self.assertEqual(lead["samples"], 3)

    def test_phase_edges(self):
        late = end(300, issued_at=at(END))
        report = run(end_forecasts=[end(-1), end(0), end(600), end(601), end(END), late])["end"]["MEASURED"]
        got = [report[p]["samples"] for p in ("OVER_20", "LEAD_10_20", "UNDER_10", "ALL")]
        self.assertEqual(got, [1, 2, 1, 4])
        self.assertEqual(report["after_end_excluded"], 2)

    def test_unissued_and_unknown_are_counted_apart(self):
        lead = run(end_forecasts=[end(60), end(120, None)])["end"]["MEASURED"]["LEAD_10_20"]
        self.assertEqual([lead[k] for k in ("expected", "unissued", "unknown")], [10, 8, 1])
        self.assertAlmostEqual(lead["missing_rate"], 0.9)
        full = run(end_forecasts=[end(t) for t in range(0, 601, 60)])["end"]["MEASURED"]["LEAD_10_20"]
        self.assertEqual(full["missing_rate"], 0)

    def test_each_game_weighs_the_same(self):
        forecasts = [end(0, 100), end(60, 100), end(120, 100), end(0, 400, "g2")]
        lead = run(events=[event(), event("g2")], end_forecasts=forecasts)["end"]["MEASURED"]["LEAD_10_20"]
        self.assertEqual([lead["mae"], lead["mae_by_game"], lead["games"]], [175, 250, 2])
        self.assertEqual([lead["hit_rate"], lead["hit_rate_by_game"]], [0.75, 0.5])

    def test_estimated_and_missing_ends_stay_out_of_measured(self):
        events = [event(basis="ESTIMATED"), event("g2", actual_end_at=None)]
        report = run(events=events, end_forecasts=[end(0, 10), end(0, 10, "g2")])["end"]
        self.assertEqual(report["ESTIMATED"]["ALL"]["samples"], 1)
        self.assertEqual(report["events_without_actual"], 1)
        lead = report["MEASURED"]["LEAD_10_20"]
        self.assertEqual(lead["status"], "NOT_EVALUATED")
        self.assertEqual([lead[k] for k in ("mae", "hit_rate", "missing_rate")], [None] * 3)

    def test_methods_are_scored_apart(self):
        forecasts = [end(0, 10), end(60, 500, method="SCHEDULE")]
        by_method = run(end_forecasts=forecasts)["end"]["MEASURED"]["LEAD_10_20"]["by_method"]
        self.assertEqual({m: s["mae"] for m, s in by_method.items()}, {"MODEL": 10, "SCHEDULE": 500})


class DemandTest(unittest.TestCase):
    def test_first_start_edges(self):
        self.assertEqual(first_start(BASE), BASE + timedelta(minutes=10))
        self.assertEqual(first_start(BASE + timedelta(seconds=1)), BASE + timedelta(minutes=15))

    def test_errors_per_origin_and_metric(self):
        forecast = demand(0, replace=[row(600, "G1", 12, 3, (1, 2)), row(600, "G2", 5)])
        # 기준시각 정각의 호출은 이미 차감됐으므로 1초 뒤의 한 팀만 신규다
        cells = [actual(exits=10, taxi=4, calls=[(0, 4), (1, 3)]), actual(origin="G2", exits=9)]
        report = run(demand_forecasts=[forecast], actuals=cells)["demand"]
        got = {m: report["MEASURED"][m]["G1"]["1"]["bias"] for m in report["MEASURED"]}
        self.assertEqual(got, {"exits": 2, "taxi_people": -1, "party_teams": 1, "party_people": 0})
        exits = report["MEASURED"]["exits"]
        self.assertEqual([exits["G2"]["1"]["mae"], exits["ALL"]["1"]["mae"]], [4, 3])
        self.assertEqual(report["forecast_rows_outside_actuals"], 4)

    def test_intervals_are_scored_apart(self):
        forecasts = [demand(0, replace=[row(900, "G1", 7)]), demand(300, 900, [row(900, "G1", 4)])]
        g1 = run(demand_forecasts=forecasts, actuals=[actual(900, exits=5)])["demand"]["MEASURED"]["exits"]["G1"]
        self.assertEqual([g1[i]["mae"] for i in ("1", "2", "3", "ALL")], [1, 2, None, 1.5])
        self.assertEqual(g1["3"]["status"], "NOT_EVALUATED")

    def test_missing_forecasts(self):
        forecasts = [
            demand(0),
            demand(-60, status="UNKNOWN"),
            demand(-120, replace=[unknown_row(600, "G1")]),
            demand(-180, issued_at=at(600)),
        ]
        g1 = run(demand_forecasts=forecasts, actuals=[actual()])["demand"]["MEASURED"]["exits"]["G1"]
        got = [g1["1"][k] for k in ("samples", "expected", "unissued", "unknown", "missing_rate")]
        self.assertEqual(got, [1, 5, 2, 2, 0.8])
        self.assertEqual([g1["ALL"][k] for k in ("expected", "unissued")], [15, 12])

    def test_zero_is_a_value_and_null_is_missing(self):
        report = run(demand_forecasts=[demand(0)], actuals=[{**actual(), "taxi_people": None}])["demand"]
        self.assertEqual(report["MEASURED"]["exits"]["G1"]["1"]["mae"], 0)
        self.assertEqual(report["MEASURED"]["taxi_people"]["G1"]["1"]["status"], "NOT_EVALUATED")
        self.assertEqual(report["cells_without_actual"]["taxi_people"], 1)

    def test_basis_is_kept_per_metric(self):
        cell = actual()
        cell["basis"]["exits"] = "ESTIMATED"
        report = run(demand_forecasts=[demand(0)], actuals=[cell])["demand"]
        for metric, expected in (("exits", [0, 1]), ("party_teams", [1, 0])):
            got = [report[basis][metric]["ALL"]["1"]["samples"] for basis in ("MEASURED", "ESTIMATED")]
            self.assertEqual(got, expected)

    def test_each_game_weighs_the_same(self):
        cells = [actual(exits=2), actual(900, exits=2), actual(origin="G2", exits=8, game="g2")]
        report = run(events=[event(), event("g2")], demand_forecasts=[demand(0)], actuals=cells)["demand"]
        total = report["MEASURED"]["exits"]["ALL"]["ALL"]
        self.assertEqual([total["mae"], total["mae_by_game"]], [4, 5])


class InputTest(unittest.TestCase):
    def test_rejected_inputs(self):
        bad_party = row(600, "G1", sizes=(5,))
        short = demand(0)
        short["rows"] = short["rows"][1:]
        unknown_zero = {**unknown_row(600, "G1"), "exits": 0}
        cases = {
            "GAME_IN_TRAINING": {"events": [event("old")]},
            "TRAINING_FROM_FUTURE": {"end_forecasts": [end(-86401)]},
            "INPUT_FROM_FUTURE": {"end_forecasts": [end(0, received_until=at(1))]},
            "ISSUED_BEFORE_AS_OF": {"end_forecasts": [end(0, issued_at=at(-1))]},
            "MODEL_VERSION_MIXED": {"demand_forecasts": [demand(0, model_version="m2")]},
            "SOURCE_MIXED": {"actuals": [{**actual(), "source": "REAL"}]},
            "TIME_NOT_AWARE": {"end_forecasts": [{**end(0), "as_of": "2026-12-01T11:05:00"}]},
            "EVENT_UNKNOWN": {"end_forecasts": [end(0, name="g9")]},
            "FORECAST_DUPLICATE": {"end_forecasts": [end(0), end(0)]},
            "ROWS_INCOMPLETE": {"demand_forecasts": [short]},
            "UNKNOWN_HAS_VALUE": {"demand_forecasts": [demand(0, replace=[unknown_zero])]},
            "PARTY_INVALID": {"demand_forecasts": [demand(0, replace=[bad_party])]},
            "COUNT_INVALID": {"actuals": [actual(exits=-1)]},
            "START_NOT_ALIGNED": {"actuals": [actual(601)]},
            "ACTUAL_DUPLICATE": {"actuals": [actual(), actual()]},
            "INPUT_INVALID": {"events": [{"source": "EXAMPLE"}]},
        }
        for code, extra in cases.items():
            with self.subTest(code), self.assertRaises(ValueError) as caught:
                run(**extra)
            self.assertEqual(str(caught.exception), code)

    def assert_rejected(self, raw, code):
        """evaluate는 정해진 코드로 거부하고, CLI는 오류 코드 2로 끝난다."""
        with self.assertRaises(ValueError) as caught:
            evaluate(raw, example=True)
        self.assertEqual(str(caught.exception), code)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "input.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(main([str(path), "--example"]), 2)
            self.assertIn(code, err.getvalue())

    def test_empty_end_time_is_invalid(self):
        for name, raw in {
            "actual_end_at": data(events=[event(actual_end_at="")], end_forecasts=[end(0)]),
            "predicted_end_at": data(end_forecasts=[end(0, predicted_end_at="")]),
        }.items():
            with self.subTest(name):
                self.assert_rejected(raw, "TIME_INVALID")

    def test_model_is_checked_without_any_records(self):
        model = data()["model"]
        self.assertEqual(run(events=[])["model_version"], "m1")
        for field in model:
            with self.subTest(missing=field):
                partial = {k: v for k, v in model.items() if k != field}
                self.assert_rejected(data(events=[], model=partial), "INPUT_INVALID")
        for field, value, code in (
            ("version", None, "INPUT_INVALID"),
            ("version", "", "INPUT_INVALID"),
            ("game_ids", None, "INPUT_INVALID"),
            ("game_ids", "old", "INPUT_INVALID"),
            ("data_until", None, "INPUT_INVALID"),
            ("data_until", "", "TIME_INVALID"),
            ("data_until", "2026-12-01T11:05:00", "TIME_NOT_AWARE"),
        ):
            with self.subTest(field, value=value):
                self.assert_rejected(data(events=[], model={**model, field: value}), code)

    def test_game_ids_must_be_non_blank_strings(self):
        def raw(trained, played):
            return data(model={**data()["model"], "game_ids": ["old", trained]}, events=[event(game_id=played)])

        self.assertEqual(evaluate(raw("122", "123"), example=True)["model_version"], "m1")
        self.assert_rejected(raw("123", "123"), "GAME_IN_TRAINING")
        for trained, played in ((123, "123"), ("123", 123), (123, 123)):
            with self.subTest(trained=trained, played=played):
                self.assert_rejected(raw(trained, played), "INPUT_INVALID")
        for bad in (None, True, 1.5, [], "", " \t"):
            with self.subTest(bad=bad):
                self.assert_rejected(raw(bad, "123"), "INPUT_INVALID")
                self.assert_rejected(raw("122", bad), "INPUT_INVALID")

    def test_game_ids_reject_surrounding_whitespace(self):
        def raw(trained="122", played="123", measured="123"):
            return data(
                model={**data()["model"], "game_ids": [trained]},
                events=[event(game_id=played)], actuals=[actual(game=measured)],
            )

        self.assertEqual(evaluate(raw(), example=True)["model_version"], "m1")
        self.assertEqual(evaluate(raw(played="1 23", measured="1 23"), example=True)["model_version"], "m1")
        self.assert_rejected(raw(measured="124"), "GAME_UNKNOWN")
        for bad in ("123 ", " 123", "123\n", "\t123", "123\u3000"):
            for field in ("trained", "played", "measured"):
                with self.subTest(field, bad=bad):
                    self.assert_rejected(raw(**{field: bad}), "INPUT_INVALID")
        for bad in (123, None, ""):
            with self.subTest("measured", bad=bad):
                self.assert_rejected(raw(measured=bad), "INPUT_INVALID")

    def test_input_times_at_as_of_are_allowed_and_absent_ones_reported(self):
        forecasts = [end(0, observed_until=at(0), received_until=at(0)), end(60)]
        self.assertEqual(run(end_forecasts=forecasts)["input_time_unverified"], 1)

    def test_real_data_rejects_synthetic_and_replay(self):
        for extra in ({"source": "SYNTHETIC"}, {"source": "REAL", "replay_id": "r1"}):
            with self.subTest(extra), self.assertRaisesRegex(ValueError, "SOURCE_MIXED"):
                evaluate(data(dataset="REAL", events=[event(**extra)]))

    def test_cli_keeps_example_and_real_apart(self):
        real = data(dataset="REAL", events=[event(source="REAL")])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "input.json"
            for raw, flags, code in (
                (data(), [], 2), (data(), ["--example"], 0), (real, [], 0), (real, ["--example"], 2),
            ):
                path.write_text(json.dumps(raw), encoding="utf-8")
                out, err = io.StringIO(), io.StringIO()
                with self.subTest(raw["dataset"], flags=flags):
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        self.assertEqual(main([str(path), *flags]), code)
                    if code:
                        self.assertIn("EXAMPLE_MODE_MISMATCH", err.getvalue())
                    else:
                        report = json.loads(out.getvalue())
                        self.assertEqual(report["performance_evidence"], raw["dataset"] == "REAL")


if __name__ == "__main__":
    unittest.main()
