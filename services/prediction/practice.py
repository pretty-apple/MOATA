"""명세 6절과 같은 모양의 연습용 학습 폴더.

SUMO 자료가 오기 전에 학습·평가 코드를 끝까지 돌려 보는 용도다.

수요 크기는 시간별 예측(songpa_taxi_predictions.csv)의 잠실2동 행사 날 택시 승차를 쓰고,
분·구역으로 나누는 방식,
종료 지연, 처리율, 도로 정체는 모두 지어낸 값이다. 여기서 나온 오차를 실제 성능으로 쓰지
않는다.
"""

import csv
import json
import math
import random
from datetime import datetime, timedelta
from pathlib import Path

from prediction import contract, targets
from prediction.dataset import ROAD_LABELS, ZONE_LABELS

MARK = "practice.json"
STADIUM = "11710670"
PEOPLE_PER_RIDE = 1.6  # 가정
BEFORE, AFTER = 75, 60  # 예정 종료 앞뒤로 만들 분
FREE = {"A-IN-1": 60, "B-IN-1": 60, "C-IN-1": 75}


def list_evenings(taxi_file, events_file):
    """[(예정 종료 KST, 관객, {시: 택시 승차})]. 저녁에 끝나는 잠실 행사만 쓴다."""

    def read(path):
        with open(path, encoding="utf-8-sig") as file:
            return list(csv.DictReader(file))

    rides = {}
    for r in read(taxi_file):
        if r["dong"] == STADIUM:
            rides[r["date"], int(r["hour"])] = float(r["taxi_rides"])
    result = {}
    for e in read(events_file):
        if (
            e["kind"] in ("show", "baseball")
            and e["end_at"]
            and (e["date"], 22) in rides
        ):
            end = datetime.strptime(e["end_at"][:16], "%Y-%m-%d %H:%M")
            if 20 <= end.hour <= 22:
                people = float(e["people"]) if e["people"] else 15000
                result[e["date"]] = (
                    end.replace(minute=end.minute // 5 * 5),
                    int(people),
                    {h: rides[e["date"], h] for h in range(18, 26)},
                )
    return [result[d] for d in sorted(result)]


def draw_count(rng, mean):
    """평균이 mean인 사람 수 (포아송)."""
    limit, count, left = math.exp(-mean), 0, rng.random()
    while left > limit:
        left *= rng.random()
        count += 1
    return count


def simulate_show(rng, run, end_kst, crowd, rides):
    """한 실행의 분 자료와 통과 이력.

    실제 종료는 예정과 다르고, 그 사실은 입력에 남기지 않는다.
    """
    end = end_kst - timedelta(hours=9)
    late = rng.choice([-3, 0, 0, 4, 8, 15])
    share = [rng.uniform(0.6, 1.4) for _ in contract.ZONES]
    minutes, passages = [], []

    def text(moment):
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    for z, zone in enumerate(contract.ZONES):
        waiting, bays = 0, rng.randint(7, 11)
        supply = rng.uniform(0.7, 1.15)
        fraction, entrance = share[z] / sum(share), f"{zone}-IN-1"
        for m in range(-BEFORE - 15, AFTER + 25):  # 앞 15분은 이력, 뒤는 정답용
            now = end + timedelta(minutes=m)
            clock = now + timedelta(hours=9)
            hour = clock.hour + (24 if clock.hour < 5 else 0)
            usual = rides.get(hour, 20) * PEOPLE_PER_RIDE / 60 * fraction
            surge = (
                math.exp(-(((m - late - 14) / 12) ** 2))
                if m > late
                else 0.12 * math.exp(-(((m - late) / 15) ** 2))
            )
            new = draw_count(rng, usual * (0.45 + 2.6 * surge))
            capacity = (
                usual * supply * (0.6 + 1.3 * min(1, max(0, m - late) / 25)) + 0.6
            )
            canceled = sum(rng.random() < 0.004 for _ in range(waiting))
            boarded = min(waiting + new - canceled, draw_count(rng, capacity))
            waiting = waiting + new - canceled - boarded
            assigned = min(waiting, draw_count(rng, 3))
            busy = min(bays, round(boarded * 1.5) + rng.randint(1, 3))
            minutes.append(
                dict(
                    run,
                    zone_id=zone,
                    bucket_at=text(now),
                    scheduled_end_at=text(end),
                    expected_attendance=crowd,
                    new_people=new,
                    canceled_people=canceled,
                    expired_people=0,
                    boarded_people=boarded,
                    unassigned_people=waiting - assigned,
                    provisional_people=0,
                    assigned_not_boarded_people=assigned,
                    waiting_people=waiting,
                    available_vehicles=draw_count(rng, 4),
                    inbound_vehicles=draw_count(rng, 2 + capacity),
                    occupied_bays=busy,
                    free_bays=bays - busy,
                    is_closed=0,
                )
            )
            for _ in range(draw_count(rng, 0.8 + 1.8 * surge)):
                entered = now + timedelta(seconds=rng.randrange(60))
                seconds = round(
                    FREE[entrance] * (1 + 1.4 * surge) * rng.uniform(0.85, 1.25)
                )
                passages.append(
                    dict(
                        run,
                        zone_id=zone,
                        entrance_id=entrance,
                        vehicle_id=f"V{len(passages)}",
                        entered_at=text(entered),
                        exited_at=text(entered + timedelta(seconds=seconds)),
                    )
                )
    return minutes, passages


def make_practice_data(folder, taxi_file, events_file, shows=24, seeds=2):
    folder, rng = Path(folder), random.Random(20261227)
    if folder.exists() and any(folder.iterdir()) and not (folder / MARK).exists():
        raise ValueError(f"{folder}에 다른 파일이 있어 쓰지 않습니다")
    nights = list_evenings(taxi_file, events_file)
    if len(nights) < shows:
        raise ValueError(f"저녁 행사가 {len(nights)}개뿐입니다")
    nights = [nights[i * len(nights) // shows] for i in range(shows)]
    out = {name: [] for name in ("inputs", "roads", "zone_y", "road_y", "quality")}
    for n, (end, crowd, rides) in enumerate(nights):
        for seed in range(seeds):
            run = dict(
                scenario_id=f"S{n:02}",
                run_id=f"R{n:02}-{seed}",
                show_id=f"PRACTICE-{end:%Y%m%d}",
            )
            minutes, passages = simulate_show(rng, run, end, crowd, rides)
            for zone in contract.ZONES:
                index = targets.index_by_minute(minutes, zone)
                times, entrance = sorted(index), f"{zone}-IN-1"
                cars = [p for p in passages if p["entrance_id"] == entrance]
                sensor = zone != "C" or n % 3 != 0  # C는 셋에 하나꼴로 관측이 없다
                for k, t in enumerate(times[:-15]):
                    row = index[t]
                    out["inputs"].append(row)
                    # 앞뒤 20분 차량만 봐도 결과가 같다 (통과시간이 5분보다 짧다)
                    first, last = (
                        contract.shift_utc(t, -1200),
                        contract.shift_utc(t, 1200),
                    )
                    near = (
                        [p for p in cars if first <= p["entered_at"] <= last]
                        if sensor
                        else []
                    )
                    key = dict(run, zone_id=zone, bucket_at=t)
                    road = targets.build_entrance_target(near, entrance, t, sensor)
                    out["roads"].append(
                        dict(
                            key,
                            entrance_id=entrance,
                            free_flow_seconds=FREE[entrance],
                            entering_vehicle_count=road["entering_vehicle_count"],
                            observed_travel_seconds=road["observed_travel_seconds"],
                        )
                    )
                    if k < 15:
                        continue
                    y = targets.build_zone_labels(index, t)
                    out["zone_y"].append({**key, **{c: y[c] for c in ZONE_LABELS}})
                    out["road_y"].append(
                        {
                            **key,
                            "entrance_id": entrance,
                            **{c: road[c] for c in ROAD_LABELS},
                        }
                    )
                    for c, value, name in [(c, y[c], None) for c in ZONE_LABELS] + [
                        (c, road[c], entrance) for c in ROAD_LABELS
                    ]:
                        out["quality"].append(
                            dict(
                                key,
                                entrance_id=name,
                                target=c,
                                valid=int(value is not None),
                            )
                        )
    key = [*contract.KEY, "bucket_at"]
    road_key = [*contract.KEY, "entrance_id", "bucket_at"]
    contract.write_csv(folder / "zone_inputs.csv", out["inputs"], contract.MINUTE)
    contract.write_csv(
        folder / "entrance_inputs.csv",
        out["roads"],
        [
            *road_key,
            "free_flow_seconds",
            "entering_vehicle_count",
            "observed_travel_seconds",
        ],
    )
    contract.write_csv(
        folder / "entrances.csv",
        [
            dict(zone_id=e[0], entrance_id=e, free_flow_seconds=s)
            for e, s in FREE.items()
        ],
        ["zone_id", "entrance_id", "free_flow_seconds"],
    )
    contract.write_csv(folder / "labels/zone.csv", out["zone_y"], [*key, *ZONE_LABELS])
    contract.write_csv(
        folder / "labels/entrance.csv", out["road_y"], [*road_key, *ROAD_LABELS]
    )
    contract.write_csv(
        folder / "label_quality.csv", out["quality"], [*road_key, "target", "valid"]
    )
    (folder / MARK).write_text(
        json.dumps({"shows": shows, "seeds": seeds}) + "\n", encoding="utf-8"
    )
    return len(out["zone_y"])
