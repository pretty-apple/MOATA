"""DB에 쌓인 호출을 분 자료로 바꿔 예측한다. worker_predict.py가 1분마다 run()을 부른다.

    호출과 상태 이력 → 구역별 최근 15분 ─┬→ 예측 → zone_metrics, forecasts
    서울시 실시간 인구 전망 (city.py) ───┘

    신규   = 최근 5분 신청 × 인구가 늘거나 줄어들 비율
    대기   = 지금 대기 + (신규 - 최근 속도로 타거나 떠날 사람) ÷ 2

앞 결과를 기억하지 않고 매번 DB에서 다시 센다. 워커가 꺼졌다 켜져도 결과가 같다.
한 분은 (t-1분, t]다 (명세의 경계).
"""

from collections import defaultdict
from datetime import timedelta
from itertools import groupby

from prediction import baseline, city, contract, predictor, store

MINUTES = 15
MINUTE = timedelta(minutes=1)
WAITING = {
    "REQUESTED": "unassigned_people",
    "PROVISIONAL": "unassigned_people",
    "CONFIRMED": "assigned_not_boarded_people",
}
LEFT = {
    "BOARDED": "boarded_people",
    "COMPLETED": "boarded_people",
    "CANCELED": "canceled_people",
    "NO_SHOW": "canceled_people",
    "UNMATCHED": "expired_people",
}
# 최근 속도가 끝까지 이어지지는 않는다. 가상 자료에서 1과 0보다 오차가 작았다. 실제
# 자료로 다시 정한다
DAMP = 0.5
LIVE, WITH_CITY = "LIVE-01", "LIVE-01+CITY"
PEOPLE = [
    "new_people",
    *dict.fromkeys(LEFT.values()),
    *dict.fromkeys(WAITING.values()),
    "provisional_people",
    "waiting_people",
]

# 호출 방식을 바꾸면 앞 호출을 MODE_CHANGED로 취소하고 parent_call_id로 이은 새 호출을
# 만든다. 같은 구역에서 옮겨 간 사람 수다
MOVED = """coalesce((select least(k.headcount, b.headcount) from calls n join
      call_conditions b using (call_id) where {link} and b.zone_id = k.zone_id and
      exists (select 1 from call_events m where m.call_id = {old} and m.after_status =
          'CANCELED' and m.reason = 'MODE_CHANGED')), 0)"""
MOVED_IN = MOVED.format(link="n.call_id = c.parent_call_id", old="c.parent_call_id")
MOVED_OUT = MOVED.format(link="n.parent_call_id = c.call_id", old="c.call_id")
# 예약은 신청한 때가 아니라 타려는 때부터 센다. 이미 끝난 호출은 최근에 바뀐 것만 읽는다
CALLS = f"""select c.call_id, k.zone_id, k.headcount, coalesce(c.scheduled_at,
    c.requested_at), e.occurred_at, e.after_status, {MOVED_IN}, {MOVED_OUT}
    from calls c join call_conditions k using (call_id) left join call_events e on
        e.call_id = c.call_id and e.occurred_at <= %(at)s
    where k.zone_id is not null and coalesce(c.scheduled_at, c.requested_at) <= %(at)s
      and (c.status = any(%(waiting)s) or exists (select 1 from call_events r where
          r.call_id = c.call_id and r.occurred_at > %(since)s))
    order by c.call_id, e.occurred_at, e.event_no"""
# 상태를 바꾸고 이력을 남기지 않은 호출, 구역이 없는 호출은 잘못 세거나 빠진다. 숨기지
# 않고 로그에 남긴다
WRONG = """select count(*) filter (where c.status <> coalesce(e.after_status,
    'REQUESTED')), count(*) filter (where k.zone_id is null)
    from calls c left join call_conditions k using (call_id) left join lateral
      (select after_status from call_events where call_id = c.call_id order by
          occurred_at desc, event_no desc limit 1) e on true
    where c.status = any(%(waiting)s)"""
ZONES = """select z.event_venue_id, z.zone_id, z.name, z.status = 'CLOSED',
      (select count(*) from bays b where b.zone_id = z.zone_id and b.status = 'OPEN'),
      (select count(distinct b.bay_id) from bays b join reservations r using (bay_id)
       where b.zone_id = z.zone_id and r.status = 'OCCUPIED' and now() >= r.start_at and
           now() < r.end_at),
      (select count(distinct t.trip_id) from call_conditions k join trip_parties p on
          p.call_id = k.call_id and p.left_at is null
       join trips t on t.trip_id = p.trip_id where k.zone_id = z.zone_id and t.status =
           'ASSIGNED')
    from zones z order by z.event_venue_id, z.name, z.zone_id"""


def find_waiting_period(start, steps):
    """(기다리기 시작한 때, 상태 변화).

    타려는 때 전에 취소한 예약은 기다린 적이 없으므로 None.
    """
    steps = sorted(steps, key=lambda s: s[0])  # 같은 시각이면 저장한 순서
    left = next((s for s in steps if s[1] in LEFT), None)
    if left and left[0] < start:
        if LEFT[left[1]] != "boarded_people":
            return None
        start = left[0]
    return start, steps


def get_status_at(start, steps, at):
    if at < start:
        return None
    return next((status for when, status in reversed(steps) if when <= at), "REQUESTED")


def count_people(calls, as_of):
    """calls는 (구역, 인원, 시작, [(시각, 상태)]) 목록. {구역: {분: 인원 수}}를 돌려준다.

    방식을 바꾼 호출은 뒤에 (앞 호출에서 온 사람, 새 호출로 간 사람)이 더 있다. 계속
    기다리던 사람이라 신규와 취소로 세지 않는다.
    """
    minutes = [as_of - MINUTE * k for k in reversed(range(MINUTES))]
    result = defaultdict(lambda: {m: dict.fromkeys(PEOPLE, 0) for m in minutes})
    for zone, people, start, steps, *moved in calls:
        moved_in, moved_out = moved or (0, 0)
        found = find_waiting_period(start, steps)
        if found is None:
            continue
        before = get_status_at(*found, minutes[0] - MINUTE)
        for m in minutes:
            now, row = get_status_at(*found, m), result[zone][m]
            if before is None and now is not None:
                row["new_people"] += people - moved_in
            if now in LEFT and before not in LEFT:
                row[LEFT[now]] += people - moved_out * (now == "CANCELED")
            if now in WAITING:
                row[WAITING[now]] += people
                row["waiting_people"] += people
                row["provisional_people"] += people * (now == "PROVISIONAL")
            before = now
    return result


def list_calls(conn, as_of):
    rows = conn.execute(
        CALLS,
        {
            "at": as_of,
            "since": as_of - MINUTE * (MINUTES + 1),
            "waiting": list(WAITING),
        },
    ).fetchall()
    for _, group in groupby(rows, key=lambda r: r[0]):
        group = list(group)
        yield *group[0][1:4], [r[4:6] for r in group if r[4]], *group[0][6:]


def group_zones(zones):
    """명세의 구역은 A·B·C 셋뿐이다.

    행사장마다 이름순으로 세 곳씩 묶어 글자를 붙인다.
    """
    for _, venue in groupby(zones, key=lambda z: z[0]):
        venue = list(venue)
        for n in range(0, len(venue), len(contract.ZONES)):
            yield dict(zip(contract.ZONES, venue[n : n + len(contract.ZONES)]))


def apply_flow(row, now, history, as_of, snapshot):
    """기준선 결과에서 신규와 대기만 흐름으로 바꾼다.

    최근 5분에 줄이 끊겼으면 처리 능력을 몰라 기준선을 그대로 둔다.
    """
    recent = [r for r in history if r["zone_id"] == now["zone_id"]][-4:] + [now]
    come = sum(r["new_people"] for r in recent)
    leave = sum(r[name] for r in recent for name in dict.fromkeys(LEFT.values()))
    first, second = (
        contract.round_half_up(
            come
            * (city.calculate_population_ratio(snapshot, as_of, m) if snapshot else 1)
        )
        for m in (2.5, 7.5)
    )
    name = WITH_CITY if snapshot else LIVE
    row.update(
        model_version=name,
        forecast_id=row["forecast_id"].replace(baseline.MODEL, name, 1),
    )
    for item, new, out in zip(
        row["forecasts"], (first, first + second), (leave, 2 * leave)
    ):
        item["new_request_people"] = new
        if item["capacity_people_per_min"] is not None:
            waiting = max(
                0, now["waiting_people"] + contract.round_half_up(DAMP * (new - out))
            )
            wait, left, level = contract.calculate_pressure(
                waiting, item["capacity_people_per_min"]
            )
            item.update(
                waiting_people=waiting,
                wait_seconds=wait,
                remaining_capacity_people=left,
                congestion_level=level,
            )


def run_forecast(conn, as_of=None):
    """한 번 예측해 저장하고 (기준 시각, 구역별 결과, 저장한 줄 수, 경고)를 돌려준다."""
    as_of = as_of or conn.execute("select date_trunc('minute', now())").fetchone()[0]
    at = contract.format_utc(as_of)
    counted = count_people(list_calls(conn, as_of), as_of)
    vehicles = dict(
        conn.execute(
            "select p.zone_id, count(*) from dispatch_presence p join shifts s using"
            " (shift_id) where s.duty_status = 'ONLINE' and p.zone_id is not null and"
            " p.received_at > now() - interval '2 minutes' group by 1"
        ).fetchall()
    )
    snapshot = city.get_latest_snapshot(conn, as_of)
    seen, saved = [], 0
    for group in group_zones(conn.execute(ZONES).fetchall()):
        given, history = [], []
        for letter, (venue, zone, _, closed, bays, occupied, inbound) in group.items():
            # shortcut: 공연 표가 없어 예정 종료 시각을 모른다. 칸을 비울 수 없어 기준
            # 시각을 넣었고, 지금 식은 읽지 않는다. 모델을 붙이기 전에 채운다
            rows = [
                {
                    "zone_id": letter,
                    "bucket_at": contract.format_utc(m),
                    "scheduled_end_at": at,
                    "expected_attendance": None,
                    "is_closed": closed,
                    **people,
                }
                for m, people in counted[zone].items()
            ]
            history += rows[:-1]
            given.append(
                {
                    "contract_version": contract.VERSION,
                    "show_id": venue,
                    **rows[-1],
                    "available_vehicles": vehicles.get(zone, 0),
                    "inbound_vehicles": inbound,
                    "occupied_bays": occupied,
                    "free_bays": 0 if closed else max(bays - occupied, 0),
                }
            )
            conn.execute(
                "insert into zone_metrics (zone_id, bucket_at, waiting, inbound,"
                " occupied_bays, boarded) values (%s, %s, %s, %s, %s, %s) on conflict"
                " (zone_id, bucket_at) do nothing",
                (
                    zone,
                    as_of,
                    rows[-1]["waiting_people"],
                    inbound,
                    occupied,
                    rows[-1]["boarded_people"],
                ),
            )
        result = predictor.predict(
            given, history, [], at, entrances=[], source="OBSERVED"
        )
        for row, now in zip(result, given):
            apply_flow(row, now, history, as_of, snapshot)
        problem = predictor.find_problem(given, result)
        if problem:
            raise ValueError(f"예측 출력 오류: {problem}")
        saved += store.save_forecasts(
            conn, result, {letter: zone[1] for letter, zone in group.items()}
        )[0]
        seen += [
            (group[row["zone_id"]][2], now, row) for now, row in zip(given, result)
        ]
    unlogged, nowhere = conn.execute(WRONG, {"waiting": list(WAITING)}).fetchone()
    warnings = [
        text
        for n, text in (
            (unlogged, f"상태와 이력이 다른 호출 {unlogged}건 (call_events를 확인)"),
            (nowhere, f"승차 구역이 없어 세지 못한 호출 {nowhere}건"),
        )
        if n
    ]
    return as_of, seen, saved, warnings
