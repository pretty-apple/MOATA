"""수요·혼잡 예측 명령.

services 폴더에서 실행한다: python -m prediction <명령> --help
"""

import argparse
import json
import sys
import time
from pathlib import Path

from prediction import contract, predictor


def write(path, text):
    """다 쓴 뒤 공개한다. B가 쓰다 만 파일을 읽지 않는다."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def dumps(rows):
    return json.dumps(rows, ensure_ascii=False, indent=2) + "\n"


def one_run(rows, show, run=None):
    """한 공연·한 실행의 줄. 실행이 여러 개면 섞지 않고 고르게 한다."""
    rows = [
        r
        for r in rows
        if r.get("show_id", show) == show and (run is None or r.get("run_id") == run)
    ]
    runs = {(r.get("scenario_id"), r.get("run_id")) for r in rows}
    if len(runs) > 1:
        raise ValueError(
            "실행이 여러 개입니다. --run-id로 고르세요:"
            f" {', '.join(sorted(str(r[1]) for r in runs))}"
        )
    return rows


def load_model(path):
    if path is None:
        return None
    from prediction.model import Model

    return Model.load(path)


def predict(args):
    given = json.loads(args.input.read_text(encoding="utf-8"))
    wrong = contract.find_b_to_e_problem(given)
    if wrong:
        raise ValueError(f"B 입력 오류: {wrong}")

    def rows(path):
        return (
            one_run(contract.read_csv(path), given[0]["show_id"], args.run_id)
            if path
            else None
        )

    if args.entrances is None:
        print("알림: 진입로 등록표가 없어 예제의 평시 60초를 씁니다.", file=sys.stderr)
    result = predictor.predict(
        given,
        rows(args.history),
        rows(args.passages) or [],
        args.as_of,
        entrances=contract.read_csv(args.entrances) if args.entrances else None,
        observations=rows(args.observations),
        model=load_model(args.model),
        source=args.source,
    )
    write(args.output, dumps(result))


def replay(args):
    minutes = one_run(
        contract.read_csv(args.data / "zone_inputs.csv"), args.show_id, args.run_id
    )
    if not minutes:
        raise ValueError("해당 공연·실행의 자료가 없습니다")
    seen = one_run(
        contract.read_csv(args.data / "entrance_inputs.csv"), args.show_id, args.run_id
    )
    entrances, model = (
        contract.read_csv(args.data / "entrances.csv"),
        load_model(args.model),
    )
    folder, spent = args.output / minutes[0]["run_id"] / args.show_id, []
    for t in sorted({r["bucket_at"] for r in minutes}):
        begin = time.perf_counter()
        given = contract.b_to_e([r for r in minutes if r["bucket_at"] == t])
        result = predictor.predict(
            given,
            minutes,
            [],
            t,
            entrances=entrances,
            observations=seen,
            model=model,
            source=args.source,
        )
        spent.append(time.perf_counter() - begin)
        write(
            folder / t.replace("-", "").replace(":", "") / "result.json", dumps(result)
        )
    spent.sort()
    print(
        f"{len(spent)}분 저장: {folder} (한 분 계산 중앙값"
        f" {spent[len(spent) // 2] * 1000:.0f}ms, 최대 {spent[-1] * 1000:.0f}ms)"
    )


def check(args):
    wrong = predictor.find_problem(
        *(json.loads(p.read_text(encoding="utf-8")) for p in (args.input, args.result))
    )
    if wrong:
        raise ValueError(wrong)
    print("결과 형식과 계산식 통과")


def store(args):
    import psycopg

    from core.config import database_url
    from prediction.store import reject_fake, save_forecasts

    rows = json.loads(args.result.read_text(encoding="utf-8"))
    wrong = contract.find_e_to_b_problem(rows)
    if wrong:
        raise ValueError(wrong)
    zones = dict(pair.split("=", 1) for pair in args.zone)
    reject_fake(rows, database_url())
    try:
        with psycopg.connect(database_url()) as conn:
            saved, known, empty = save_forecasts(conn, rows, zones)
    except psycopg.Error as error:
        raise ValueError(f"DB에 저장하지 못했습니다: {error}") from None
    print(f"저장 {saved}줄, 이미 있음 {known}줄, 값이 없어 뺌 {empty}줄")


def practice(args):
    from prediction.practice import make_practice_data

    print(
        "구역·분 정답 줄:",
        make_practice_data(args.output, args.taxi, args.events, args.shows, args.seeds),
    )


def load_data(folder):
    from prediction import dataset
    from prediction.practice import MARK

    rows, info = dataset.load_dataset(folder)
    return rows, {**info, "practice": (folder / MARK).exists()}


def train(args):
    from prediction import model

    rows, info = load_data(args.data)
    made = model.train_model(rows, "PRACTICE" if info["practice"] else "LGBM-01", info)
    made.save(args.output)
    print("모델:", made.version)
    for name, choice in made.info["choices"].items():
        print(f"  {name}: {choice}")


def evaluate(args):
    from prediction import evaluate as compare

    rows, info = load_data(args.data)
    model = load_model(args.model)
    if info["data"] != model.info["data"]:
        print("알림: 모델을 학습한 자료와 다른 자료입니다.", file=sys.stderr)
    text = compare.format_report(
        compare.compare_with_baseline(rows, model, args.split), model, args.split, info
    )
    write(args.output, text)
    print(text)


def hourly(args):
    from prediction.hourly import run_hourly

    run_hourly(args.data, args.tables, args.rides, args.output)


def egress(args):
    from prediction.egress import forecast_egress
    from prediction.scenarios import SCENARIOS, shift_scenario

    if args.scenario not in SCENARIOS:
        raise ValueError(f"없는 시나리오입니다: {args.scenario}")
    past = SCENARIOS[args.scenario]
    now = contract.parse_utc(args.started_at)
    scenario = shift_scenario(past, past.story_started_at, now)
    result = forecast_egress(
        list(scenario.sessions),
        list(scenario.hours),
        scenario.zone_shares,
        now,
        is_replay=True,
    )
    write(args.output, dumps(result))
    print("예시로 넣은 값:", *scenario.examples, sep="\n- ")


def event_day(args):
    from prediction.event_day import predict_event_taxi

    table = predict_event_taxi(args.data, args.tables, args.rides, args.day)
    print(table[table.hour >= 17].round(1).to_string(index=False))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="prediction", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(work, text, **options):
        command = commands.add_parser(work.__name__, help=text)
        command.set_defaults(work=work)
        for name, option in options.items():
            command.add_argument(
                "--" + name.replace("_", "-"),
                **{"type": Path, "required": True, **option},
            )

    source = dict(
        type=str,
        required=False,
        default="SIMULATION",
        choices=("SIMULATION", "OBSERVED"),
    )
    optional, text, number = (
        dict(required=False),
        dict(type=str),
        dict(type=int, required=False),
    )
    model = dict(required=False, help="학습한 모델 파일. 없으면 기준선")
    add(
        predict,
        "한 분 예측",
        input={},
        as_of=text,
        history={},
        passages=optional,
        observations=optional,
        entrances=optional,
        run_id={**text, **optional},
        model=model,
        source=source,
        output={},
    )
    add(
        replay,
        "학습 폴더의 한 공연을 분마다 예측",
        data={},
        show_id=text,
        run_id={**text, **optional},
        model=model,
        source=source,
        output={},
    )
    add(check, "B에 보내기 전 형식·계산식 점검", input={}, result={})
    add(
        store,
        "결과를 forecasts 표에 저장",
        result={},
        zone=dict(
            type=str,
            action="append",
            metavar="A=zone_...",
            help="구역 이름과 승차 구역 ID. 여러 번 쓴다",
        ),
    )
    add(
        practice,
        "연습용 학습 폴더 만들기",
        taxi={},
        events={},
        output={},
        shows={**number, "default": 24},
        seeds={**number, "default": 2},
    )
    add(train, "모델 학습", data={}, output={})
    add(
        evaluate,
        "기준선과 비교",
        data={},
        model={},
        output={},
        split=dict(
            type=str, required=False, default="valid", choices=("valid", "test")
        ),
    )
    add(
        hourly,
        "동별 시간별 수요와 택시 승차 예측",
        data={},
        tables={},
        rides={},
        output={},
    )
    add(
        egress,
        "지난 행사를 재생할 때 10분마다 나올 사람 예측",
        scenario={**text, "required": False, "default": "jamsil-2024-08-03"},
        started_at=text,
        output={},
    )
    add(
        event_day,
        "행사 하루에 늘어나는 시간별 택시 승차 (시나리오의 hours)",
        data={},
        tables={},
        rides={},
        day=text,
    )
    args = parser.parse_args(argv)
    try:
        args.work(args)
    except (ValueError, OSError) as error:
        print(f"오류: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
