"""be-forecast.v0.1 예측기. 명세 7절의 상황을 하나씩 확인한다."""

import copy
import json
from pathlib import Path

import pytest

from prediction import contract, predictor
from prediction.__main__ import main

KIT = Path(__file__).parent / "forecast_kit"
AS_OF = "2026-12-24T13:00:00Z"


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


@pytest.fixture
def given():
    return read(KIT / "inputs/b_to_e.json")


@pytest.fixture
def minutes():
    return contract.read_csv(KIT / "inputs/zone_minutes.csv")


@pytest.fixture
def passages():
    return contract.read_csv(KIT / "inputs/entrance_passages.csv")


@pytest.fixture(scope="module")
def model():
    """예제 줄을 조금씩 바꿔 만든 작은 모델. 정확도가 아니라 연결을 확인한다."""
    pytest.importorskip("lightgbm")
    import random

    from prediction import model as made
    from prediction.features import ROAD, ZONE

    rng, rows = random.Random(0), []
    for n in range(600):
        zone = {c: rng.randint(0, 20) for c in ZONE} | {"zone_no": n % 3}
        road = {c: rng.randint(0, 20) for c in ROAD} | {
            "zone_no": n % 3,
            "observed_travel_seconds": rng.randint(50, 120),
        }
        common = {"split": "train" if n < 400 else "valid"}
        rows.append(
            {
                **common,
                "x": zone,
                "y": {
                    "new_5m": zone["new_people_5m"] + zone["waiting_people"],
                    "new_next": zone["new_people_5m"] + 9,
                    "waiting_5m": zone["waiting_people"] + zone["new_people_5m"],
                    "waiting_10m": max(0, zone["waiting_people"] - 5),
                },
            }
        )
        rows.append(
            {
                **common,
                "x": road,
                "y": {
                    "travel_5m": (
                        road["observed_travel_seconds"] + 2 * road["inbound_vehicles"]
                    ),
                    "travel_10m": road["observed_travel_seconds"] + 30,
                },
            }
        )
    result = made.train_model(rows)
    assert set(result.boosters) == set(made.TARGETS)
    return result


def cli(tmp_path, *more, **paths):
    files = {
        "input": KIT / "inputs/b_to_e.json",
        "history": KIT / "inputs/zone_minutes.csv",
        "passages": KIT / "inputs/entrance_passages.csv",
        **paths,
    }
    out = tmp_path / "result.json"
    code = main(
        [
            "predict",
            "--as-of",
            AS_OF,
            "--output",
            str(out),
            *(v for k, p in files.items() for v in (f"--{k}", str(p))),
            *more,
        ]
    )
    return code, out


def test_baseline_matches_the_kit(tmp_path):
    code, out = cli(tmp_path)
    assert code == 0 and read(out) == read(KIT / "expected/result.json")
    assert (
        main(
            ["check", "--input", str(KIT / "inputs/b_to_e.json"), "--result", str(out)]
        )
        == 0
    )
    assert list(tmp_path.iterdir()) == [out]  # 쓰다 만 파일이 남지 않는다


def test_model_result_follows_the_contract(given, minutes, passages, model):
    rows = predictor.predict(given, minutes, passages, AS_OF, model=model)
    assert predictor.find_problem(given, rows) is None
    # 재실행하면 같다
    assert rows == predictor.predict(given, minutes, passages, AS_OF, model=model)
    assert len({r["forecast_id"] for r in rows}) == 3 and {
        r["model_version"] for r in rows
    } == {model.version}
    base = predictor.predict(given, minutes, passages, AS_OF)
    assert (
        rows[0]["forecasts"][0]["new_request_people"]
        != base[0]["forecasts"][0]["new_request_people"]
    )
    c = rows[2]["forecasts"][0]  # C는 도로 관측이 없어도 구역 예측은 남는다
    assert (
        c["waiting_people"] is not None and c["entrances"][0]["travel_seconds"] is None
    )


def test_model_result_matches_the_json_schema(given, minutes, passages, model):
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(given, read(KIT / "schema/b_to_e.schema.json"))
    jsonschema.validate(
        predictor.predict(given, minutes, passages, AS_OF, model=model),
        read(KIT / "schema/e_to_b.schema.json"),
    )


def test_saved_model_predicts_the_same(tmp_path, given, minutes, passages, model):
    model.save(tmp_path / "model.json")
    code, out = cli(tmp_path, "--model", str(tmp_path / "model.json"))
    assert code == 0 and read(out) == predictor.predict(
        given, minutes, passages, AS_OF, model=model
    )


def test_only_received_zones_are_returned(given, minutes, passages, model):
    every = predictor.predict(given, minutes, passages, AS_OF, model=model)
    assert (
        predictor.predict(given[1:2], minutes, passages, AS_OF, model=model)
        == every[1:2]
    )


def test_future_does_not_change_the_forecast(given, minutes, passages, model):
    expected = predictor.predict(given, minutes, passages, AS_OF, model=model)
    later = [
        {**r, "bucket_at": contract.shift_utc(AS_OF, 60), "new_people": 999}
        for r in minutes
        if r["bucket_at"] == AS_OF
    ]
    leaving = [
        {**p, "exited_at": p["exited_at"] or contract.shift_utc(AS_OF, 500)}
        for p in passages
    ]
    coming = [
        {
            **passages[0],
            "vehicle_id": "later",
            "entered_at": contract.shift_utc(AS_OF, 5),
            "exited_at": contract.shift_utc(AS_OF, 9),
        }
    ]
    assert (
        predictor.predict(given, minutes + later, leaving + coming, AS_OF, model=model)
        == expected
    )


def test_missing_history_is_unknown_but_zero_is_zero(given, minutes, passages, model):
    gap = [
        r
        for r in minutes
        if not (r["zone_id"] == "A" and r["bucket_at"] == "2026-12-24T12:58:00Z")
    ]
    a = predictor.predict(given, gap, passages, AS_OF, model=model)[0]["forecasts"][0]
    assert (
        a["new_request_people"] is None
        and a["capacity_people_per_min"] is None
        and a["wait_seconds"] is None
    )
    assert a["waiting_people"] is not None
    quiet = [{**r, "new_people": 0} for r in minutes]
    now = [{**r, "new_people": 0} for r in given]
    assert (
        predictor.predict(now, quiet, passages, AS_OF)[0]["forecasts"][0][
            "new_request_people"
        ]
        == 0
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda rows: rows.append(copy.deepcopy(rows[0])),
        lambda rows: rows[0].update(show_id="SHOW-02"),
        lambda rows: rows[0].update(bucket_at="2026-12-24T12:59:00Z"),
        lambda rows: rows[0].update(contract_version="be-forecast.v0.2"),
        lambda rows: rows[0].pop("waiting_people"),
    ],
)
def test_wrong_input_publishes_nothing(tmp_path, given, change, capsys):
    change(given)
    (tmp_path / "input.json").write_text(json.dumps(given), encoding="utf-8")
    code, out = cli(tmp_path, input=tmp_path / "input.json")
    assert code == 1 and not out.exists() and "오류" in capsys.readouterr().err


def test_mixed_runs_are_refused(tmp_path, minutes, capsys):
    contract.write_csv(
        tmp_path / "two.csv",
        minutes + [{**r, "run_id": "R02"} for r in minutes],
        contract.MINUTE,
    )
    code, _ = cli(tmp_path, history=tmp_path / "two.csv")
    assert code == 1 and "--run-id" in capsys.readouterr().err
    assert cli(tmp_path, "--run-id", "R01", history=tmp_path / "two.csv")[0] == 0


def test_splits_keep_a_show_together(tmp_path):
    from prediction.dataset import split_runs

    def row(day, run, **more):
        return {
            "scenario_id": "S",
            "run_id": run,
            "show_id": f"D{day}",
            "bucket_at": f"2026-12-{day:02}T13:00:00Z",
            **more,
        }

    rows = [row(day, f"{day}-{seed}") for day in range(1, 11) for seed in (0, 1)]
    found, _ = split_runs(rows, tmp_path)
    assert [found["S", f"{d}-0", f"D{d}"] for d in range(1, 11)] == ["train"] * 6 + [
        "valid"
    ] * 2 + ["test"] * 2
    assert all(
        found["S", f"{d}-0", f"D{d}"] == found["S", f"{d}-1", f"D{d}"]
        for d in range(1, 11)
    )
    with pytest.raises(ValueError, match="두 분할"):
        split_runs([row(1, "a", split="train"), row(1, "b", split="test")], tmp_path)


def test_invalid_labels_are_dropped(tmp_path):
    from prediction.dataset import ROAD_LABELS, read_labels

    keys = [*contract.KEY, "entrance_id", "bucket_at"]
    key = dict(zip(keys, ("S", "R", "D", "A", "A-IN-1", AS_OF)))
    contract.write_csv(
        tmp_path / "labels/entrance.csv",
        [{**key, ROAD_LABELS[0]: 70, ROAD_LABELS[1]: 0}],
        [*keys, *ROAD_LABELS],
    )
    contract.write_csv(
        tmp_path / "label_quality.csv",
        [
            {**key, "target": ROAD_LABELS[0], "valid": 1},
            {**key, "target": ROAD_LABELS[1], "valid": 0},
        ],
        [*keys, "target", "valid"],
    )
    assert list(read_labels(tmp_path, "entrance", ROAD_LABELS, keys).values()) == [
        {ROAD_LABELS[0]: 70, ROAD_LABELS[1]: None}
    ]


def test_store_shows_up_for_the_operator(api, given, minutes, passages):
    from datetime import datetime, timezone

    from prediction.store import save_forecasts

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:00Z")
    late = contract.get_seconds_between(AS_OF, now)
    for r in given + minutes:
        r["bucket_at"] = contract.shift_utc(r["bucket_at"], late)
    rows = predictor.predict(given, minutes, passages, now)
    venue = api.sql(
        "insert into event_venues (name) values ('예측 시험장') returning"
        " event_venue_id"
    )[0][0]
    zones = {
        z: api.sql(
            "insert into zones (event_venue_id, name, location, status) values (%s, %s,"
            " 'SRID=4326;POINT(127.07 37.51)', 'OPEN') returning zone_id",
            venue,
            z,
        )[0][0]
        for z in contract.ZONES
    }
    assert save_forecasts(api.conn, rows, zones) == (6, 0, 0)
    assert save_forecasts(api.conn, rows, zones) == (0, 6, 0)  # 다시 보내도 늘지 않는다
    from backoffice.field import ZONES

    seen = {r[1]: r[10] for r in api.sql(ZONES, venue, venue)}
    assert seen["B"]["5"] == {
        "wait_seconds": 360,
        "remaining_capacity": 0,
        "waiting_passenger_count": 12,
    }
    rows[0]["forecasts"][0].update(
        waiting_people=None, wait_seconds=None, remaining_capacity_people=None
    )
    api.sql("delete from forecasts where zone_id = any(%s)", list(zones.values()))
    assert save_forecasts(api.conn, rows, zones) == (5, 0, 1)
    with pytest.raises(ValueError, match="구역"):
        save_forecasts(api.conn, rows, {"A": zones["A"]})


def test_simulated_forecast_stays_local(given, minutes, passages):
    from prediction.store import reject_fake

    rows = predictor.predict(given, minutes, passages, AS_OF)
    reject_fake(rows, "postgresql://nmm:x@localhost:5432/nmm")
    for url in (
        "postgresql://nmm:x@db.example.com/nmm",
        "postgresql://nmm:x@localhost/nmm?hostaddr=192.0.2.1",
    ):
        with pytest.raises(ValueError, match="로컬"):
            reject_fake(rows, url)
