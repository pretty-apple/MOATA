import os
import threading
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from prediction import demand_inputs

AS_OF = datetime(2026, 1, 5, 11, 5, tzinfo=timezone.utc)
MINUTE, TICK = timedelta(minutes=1), timedelta(microseconds=1)
START = AS_OF + 10 * MINUTE
CELL = "다사62254600"
ORIGINS = [CELL, "다사62254625", "다사62004600", "다사62004625"]
ORIGINS += ["다사62504600", "다사62504625", "다사62254575", "다사62004575"]
INSIDE, OUTSIDE = (962_300, 1_946_100), (962_900, 1_946_100)
POINT = "st_transform(st_setsrid(st_makepoint(%s, %s), 5179), 4326)::geography"


def make_ctx(as_of=AS_OF, start=None):
    if start is None:
        start = demand_inputs.EPOCH + timedelta(
            seconds=-(-(as_of + 10 * MINUTE).timestamp() // 300) * 300
        )
    return {
        "forecast_id": "df_test",
        "event_venue_id": "venue_a",
        "as_of": as_of,
        "starts": [start + 5 * MINUTE * n for n in range(3)],
        "origins": ORIGINS,
        "profiles": {},
    }


def add_zone(conn, zone_id, venue_id, point):
    conn.execute(
        "insert into zones (zone_id, event_venue_id, name, location, status)"
        f" values (%s, %s, %s, {POINT}, 'OPEN')",
        (zone_id, venue_id, zone_id, *map(float, point)),
    )


@pytest.fixture
def conn(request):
    if not os.getenv("DATABASE_URL"):
        pytest.skip("Postgres 없음")
    url = request.getfixturevalue("url")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("truncate event_venues, parties, fare_policies cascade")
        for venue, point in (("venue_a", INSIDE), ("venue_b", (980_000, 1_946_100))):
            conn.execute("insert into event_venues values (%s, %s)", (venue, venue))
            add_zone(conn, venue.replace("venue", "zone"), venue, point)
        conn.execute(
            "insert into fare_policies (policy_id, policy_name, version, region,"
            " valid_from, eligibility, fare_rule)"
            " values ('pol_test', '시험', 1, '서울', now(), '{}', '{}')"
        )
        yield conn


def add_call(
    conn,
    leaves_at=START,
    requested_at=AS_OF - 60 * MINUTE,
    point=INSIDE,
    zone="zone_a",
    size=2,
    parent=None,
    is_reserved=True,
):
    party = conn.execute(
        "insert into parties (party_status, mode) values ('ACTIVE', 'SOLO')"
        " returning party_id"
    ).fetchone()[0]
    call = conn.execute(
        "insert into calls (party_id, parent_call_id, policy_id, origin, origin_name,"
        " mode, payment_type, request_key, requested_at, scheduled_at)"
        f" values (%s, %s, 'pol_test', {POINT}, '시험', 'SOLO', 'CARD', %s, %s, %s)"
        " returning call_id",
        (
            party,
            parent,
            *map(float, point),
            uuid.uuid4().hex,
            requested_at,
            leaves_at if is_reserved else None,
        ),
    ).fetchone()[0]
    conn.execute(
        "insert into call_conditions (call_id, zone_id, ready_at, headcount, taxi_type)"
        " values (%s, %s, %s, %s, 'MEDIUM')",
        (call, zone, leaves_at, size),
    )
    return call


def move(conn, call, *steps):
    """steps는 (앞 상태, 뒤 상태, 시각)."""
    for before, after, at in steps:
        conn.execute("update calls set status = %s where call_id = %s", (after, call))
        conn.execute(
            "insert into call_events (call_id, before_status, after_status, actor,"
            " occurred_at) values (%s, %s, %s, 'SYSTEM', %s)",
            (call, before, after, at),
        )


def edit(conn, call, scheduled_at):
    """예약 변경(reservations.service._change)처럼 이력 없이 version만 올린다."""
    conn.execute(
        "update calls set scheduled_at = %s, version = version + 1 where call_id = %s",
        (scheduled_at, call),
    )


def load_ids(conn, ctx=None):
    return {c["call_id"] for c in demand_inputs.read_calls(conn, ctx or make_ctx())}


@pytest.mark.parametrize("late, minutes", [(0, 15), (1, 20), (299, 20), (300, 20)])
def test_first_slot_is_rounded_up(late, minutes):
    as_of = AS_OF + timedelta(seconds=late)
    start = AS_OF + (minutes - 5) * MINUTE
    assert len(demand_inputs._check(make_ctx(as_of, start))) == 8
    with pytest.raises(ValueError, match="STARTS_INVALID"):
        demand_inputs._check(make_ctx(as_of, start + 5 * MINUTE))


def test_wrong_context_is_rejected():
    with pytest.raises(ValueError, match="AS_OF_INVALID"):
        demand_inputs._check({**make_ctx(), "as_of": AS_OF.replace(tzinfo=None)})
    for origins in ([], [CELL, CELL], ["다사6225460"], ["다사62264600"], ["AB62254600"]):
        with pytest.raises(ValueError, match="ORIGINS_INVALID"):
            demand_inputs._check({**make_ctx(), "origins": origins})


def test_cell_includes_its_lower_left_corner():
    assert demand_inputs._corner("다사62004575") == (962_000, 1_945_750)
    assert demand_inputs._corner(CELL) == (962_250, 1_946_000)
    assert [demand_inputs._floor(x) for x in (962_249.999, 962_250, 962_499.999)] == [
        962_000,
        962_250,
        962_250,
    ]


def test_only_real_sessions_of_the_venue_are_read(conn):
    conn.execute(
        "insert into event_replays (replay_id, scenario_id, event_venue_id,"
        " story_started_at, started_at) values ('rpl_test', 's', 'venue_a', %s, %s)",
        (AS_OF, AS_OF),
    )
    now = conn.execute("select now()").fetchone()[0]
    end = now + 15 * MINUTE
    for name, venue, replay, ends_at in (
        ("real", "venue_a", None, end),
        ("replay", "venue_a", "rpl_test", end),
        ("other", "venue_b", None, end),
        ("old", "venue_a", None, now - timedelta(days=2)),
    ):
        conn.execute(
            "insert into event_sessions (event_session_id, event_venue_id, replay_id,"
            " name, kind, starts_at, expected_end_at, attendance)"
            " values (%s, %s, %s, %s, 'CONCERT', %s, %s, 9000)",
            (name, venue, replay, name, ends_at - 120 * MINUTE, ends_at),
        )
    sessions = demand_inputs.read_sessions(conn, "venue_a")
    assert sessions == [
        {
            "id": "real",
            "kind": "CONCERT",
            "starts_at": end - 120 * MINUTE,
            "expected_end_at": end,
            "attendance": 9000,
            "previous_attendance": None,
            "inning": None,
            "score_gap": None,
            "capacity": None,
            "kopis_hall_id": None,
        }
    ]
    assert sessions[0]["starts_at"].utcoffset() == timedelta(0)
    conn.execute("update event_sessions set expected_end_at = 'infinity'")
    with pytest.raises(ValueError, match="INPUT_INVALID"):
        demand_inputs.read_sessions(conn, "venue_a")


def test_calls_are_cut_by_time_cell_and_venue(conn):
    first = add_call(conn, requested_at=AS_OF)
    last = add_call(conn, START + 15 * MINUTE - TICK, is_reserved=False, zone=None)
    add_call(conn, requested_at=AS_OF + TICK)
    add_call(conn, START - TICK)
    add_call(conn, START + 15 * MINUTE)
    add_call(conn, point=OUTSIDE)
    add_call(conn, zone="zone_b")
    calls = {c["call_id"]: c for c in demand_inputs.read_calls(conn, make_ctx())}
    assert set(calls) == {first, last}
    assert calls[first] == {
        "call_id": first,
        "parent_call_id": None,
        "requested_at": AS_OF,
        "first_requested_at": AS_OF,
        "leaves_at": START,
        "origin": CELL,
        "size": 2,
        "status": "REQUESTED",
    }
    assert calls[last]["leaves_at"] == START + 15 * MINUTE - TICK


def test_status_is_the_one_at_as_of(conn):
    before, after, assigned = (add_call(conn) for _ in range(3))
    move(conn, before, ("REQUESTED", "CANCELED", AS_OF))
    # 확정이 풀리고 취소되는 일은 한 시각에 저장된다. 맨 앞 변화의 앞 상태가 그때의 상태다
    late = AS_OF + TICK
    move(conn, after, ("REQUESTED", "CONFIRMED", AS_OF - MINUTE))
    move(conn, after, ("CONFIRMED", "REQUESTED", late), ("REQUESTED", "CANCELED", late))
    move(conn, assigned, ("REQUESTED", "CONFIRMED", AS_OF - MINUTE))
    calls = demand_inputs.read_calls(conn, make_ctx())
    assert {c["call_id"]: c["status"] for c in calls} == {
        after: "CONFIRMED",
        assigned: "CONFIRMED",
    }


@pytest.mark.parametrize("gap, is_switched", [(-MINUTE, True), (MINUTE, False)])
def test_a_switched_call_is_counted_once(conn, gap, is_switched):
    at = AS_OF + gap
    parent = add_call(conn)
    move(conn, parent, ("REQUESTED", "CANCELED", at))
    child = add_call(conn, requested_at=at, parent=parent)
    calls = demand_inputs.read_calls(conn, make_ctx())
    assert {c["call_id"]: c["status"] for c in calls} == (
        {parent: "CANCELED", child: "REQUESTED"}
        if is_switched
        else {parent: "REQUESTED"}  # 기준 시각 뒤의 취소와 새 호출은 아직 모른다
    )
    assert {c["first_requested_at"] for c in calls} == {AS_OF - 60 * MINUTE}


@pytest.mark.parametrize(
    "canceled, rebooked, is_unknown",
    [
        (-MINUTE, TICK, True),
        (0 * TICK, TICK, True),
        (TICK, TICK, False),  # 기준 시각에 유효하던 앞 호출로 이미 뺐다
        (-MINUTE, 0 * TICK, False),  # 다시 부른 호출도 기준 시각까지 들어왔다
    ],
)
def test_rebooking_that_nobody_subtracts_is_unknown(
    conn, canceled, rebooked, is_unknown
):
    parent = add_call(conn)
    move(conn, parent, ("REQUESTED", "CANCELED", AS_OF + canceled))
    child = add_call(conn, requested_at=AS_OF + rebooked, parent=parent)
    if is_unknown:
        with pytest.raises(ValueError, match="CALL_REBOOKED_AFTER_AS_OF"):
            demand_inputs.read_calls(conn, make_ctx())
    else:
        calls = demand_inputs.read_calls(conn, make_ctx())
        active = [c["call_id"] for c in calls if c["status"] == "REQUESTED"]
        assert active == [child if rebooked <= 0 * TICK else parent]


@pytest.mark.parametrize(
    "parent",
    [
        {"point": OUTSIDE},
        {"leaves_at": START - TICK},
        {"leaves_at": START + 15 * MINUTE},
        {"zone": "zone_b"},
    ],
)
def test_switch_from_a_call_we_did_not_subtract_is_unknown(conn, parent):
    """앞 호출이 기준 시각에 유효했어도 예측 칸, 구간, 행사장 밖이면 뺀 적이 없다."""
    late = AS_OF + TICK
    parent = add_call(conn, **parent)
    assert load_ids(conn) == set()
    move(conn, parent, ("REQUESTED", "CANCELED", late))
    child = add_call(conn, START + 5 * MINUTE, requested_at=late, parent=parent)
    with pytest.raises(ValueError, match="CALL_REBOOKED_AFTER_AS_OF"):
        demand_inputs.read_calls(conn, make_ctx())
    calls = demand_inputs.read_calls(conn, make_ctx(AS_OF + MINUTE))  # 다음 분에 풀린다
    assert {c["call_id"]: c["status"] for c in calls} == {
        parent: "CANCELED",
        child: "REQUESTED",
    }


@pytest.mark.parametrize(
    "change, is_unknown",
    [
        ({"point": (962_300, 1_946_300)}, True),  # 바로 북쪽 예측 격자
        ({"leaves_at": START + 10 * MINUTE}, True),
        ({"size": 3}, True),
        # 같은 격자와 구간 안에서 옮긴 것은 같은 칸이다
        ({"leaves_at": START + 10 * MINUTE - TICK, "point": (962_490, 1_946_240)}, False),
        # 예측 밖으로 옮기면 뺄 예측이 없다. 기준 시각 뒤에 취소만 한 것과 같다
        ({"point": OUTSIDE}, False),
        ({"leaves_at": START + 15 * MINUTE}, False),
    ],
)
def test_switch_to_another_place_is_unknown(conn, change, is_unknown):
    """앞 호출의 칸에서 뺐으므로 옮겨 간 칸에서는 아무도 빼지 않는다."""
    late = AS_OF + TICK
    parent = add_call(conn, START + 5 * MINUTE)
    move(conn, parent, ("REQUESTED", "CANCELED", late))
    values = {"leaves_at": START + 5 * MINUTE, **change}
    child = add_call(conn, requested_at=late, parent=parent, **values)
    if not is_unknown:
        assert load_ids(conn) == {parent}
        return
    with pytest.raises(ValueError, match="CALL_REBOOKED_AFTER_AS_OF"):
        demand_inputs.read_calls(conn, make_ctx())
    # 다음 분에는 옮겨 간 칸에서 뺀다
    calls = demand_inputs.read_calls(conn, make_ctx(AS_OF + MINUTE))
    assert {c["call_id"]: c["status"] for c in calls} == {
        parent: "CANCELED",
        child: "REQUESTED",
    }


def test_switch_is_compared_with_the_call_alive_at_as_of(conn):
    """더 앞의 끝난 호출이나 기준 시각 뒤에 거쳐 간 호출이 아니라 실제로 뺀 호출과 견준다."""
    late, other = AS_OF + TICK, (962_300, 1_946_300)
    first = add_call(conn, point=other)
    move(conn, first, ("REQUESTED", "CANCELED", AS_OF - MINUTE))
    alive = add_call(conn, requested_at=AS_OF - MINUTE, parent=first)
    move(conn, alive, ("REQUESTED", "CANCELED", late))
    passed = add_call(conn, requested_at=late, point=other, parent=alive)
    with pytest.raises(ValueError, match="CALL_REBOOKED_AFTER_AS_OF"):
        demand_inputs.read_calls(conn, make_ctx())
    move(conn, passed, ("REQUESTED", "CANCELED", late + TICK))
    add_call(conn, requested_at=late + TICK, parent=passed)  # 뺀 칸으로 돌아왔다
    assert load_ids(conn) == {first, alive}


def test_only_a_live_rebooking_in_our_cells_is_unknown(conn):
    late = AS_OF + TICK

    def rebook(*args, **kwargs):
        parent = add_call(conn)
        move(conn, parent, ("REQUESTED", "UNMATCHED", AS_OF - MINUTE))
        return add_call(conn, *args, requested_at=late, parent=parent, **kwargs)

    rebook(START - TICK)
    rebook(START + 15 * MINUTE)
    rebook(point=OUTSIDE)
    # 처음부터 기준 시각 뒤에 시작한 일행은 읽는 쪽이 뺀다
    first = add_call(conn, requested_at=late)
    move(conn, first, ("REQUESTED", "CANCELED", late))
    add_call(conn, requested_at=late, parent=first)
    ended = rebook()
    move(conn, ended, ("REQUESTED", "CANCELED", late))
    assert load_ids(conn) == set()
    add_call(conn, requested_at=late + TICK, parent=ended)  # 두 번째로 다시 부름
    with pytest.raises(ValueError, match="CALL_REBOOKED_AFTER_AS_OF"):
        demand_inputs.read_calls(conn, make_ctx())


@pytest.mark.parametrize(
    "canceled, point, is_unknown",
    [
        (-MINUTE, INSIDE, True),
        (-MINUTE, OUTSIDE, False),
        (TICK, INSIDE, False),  # 정상 전환. 앞 호출로 이미 뺐다
    ],
)
def test_rebooking_that_prefers_another_venue(conn, canceled, point, is_unknown):
    """희망 구역이 승차 지점으로 등록돼 있지 않으면 추천이 우리 행사장의 호출로 셀 수 있다."""
    parent = add_call(conn)
    move(conn, parent, ("REQUESTED", "CANCELED", AS_OF + canceled))
    add_call(conn, requested_at=AS_OF + TICK, point=point, zone="zone_b", parent=parent)
    if is_unknown:
        with pytest.raises(ValueError, match="CALL_REBOOKED_AFTER_AS_OF"):
            demand_inputs.read_calls(conn, make_ctx())
    else:
        assert load_ids(conn) == ({parent} if canceled > 0 * TICK else set())


def add_chain(conn):
    """다른 행사장과 시간대에서 두 번 끝난 뒤 다시 부른 호출. 기준 시각 뒤에 취소된다."""
    ago = [AS_OF - n * MINUTE for n in (90, 60, 30)]
    root = add_call(conn, START - 60 * MINUTE, ago[0], OUTSIDE, "zone_b", size=4)
    middle = add_call(conn, START + 60 * MINUTE, ago[1], parent=root)
    child = add_call(conn, requested_at=ago[2], parent=middle)
    move(conn, root, ("REQUESTED", "CANCELED", ago[1]))
    move(conn, middle, ("REQUESTED", "UNMATCHED", ago[2]))
    move(conn, child, ("REQUESTED", "CANCELED", AS_OF + TICK))
    return root, middle, child


def test_every_ended_ancestor_is_returned(conn):
    root, middle, child = add_chain(conn)
    calls = {c["call_id"]: c for c in demand_inputs.read_calls(conn, make_ctx())}
    fields = ("parent_call_id", "status", "leaves_at", "origin", "size")
    assert {i: tuple(c[f] for f in fields) for i, c in calls.items()} == {
        root: (None, "CANCELED", None, None, None),
        middle: (root, "UNMATCHED", None, None, None),
        child: (middle, "REQUESTED", START, CELL, 2),
    }
    assert {c["first_requested_at"] for c in calls.values()} == {AS_OF - 90 * MINUTE}


def test_new_party_model_subtracts_a_chain_once(conn):
    model = pytest.importorskip("prediction.new_parties", reason="#560 미설치")
    add_chain(conn)
    profiles = {"app_share": 1, "party_weights": [1, 0, 0, 0], "pool_rate": 0}
    ctx = {**make_ctx(), "profiles": profiles}
    people = {(s, o): 5 for s in ctx["starts"] for o in ORIGINS}
    parties = model.predict(ctx, people, demand_inputs.read_calls(conn, ctx))
    assert {k: len(v) for k, v in parties.items()} == {**people, (START, CELL): 3}


@pytest.mark.parametrize(
    "parents, reason",
    [
        ({"a": "gone"}, "CALL_CHAIN_MISSING"),
        ({"a": "b", "b": "gone"}, "CALL_CHAIN_MISSING"),
        ({"a": "b", "b": "a"}, "CALL_CHAIN_CYCLE"),
    ],
)
def test_broken_chain_is_rejected(parents, reason):
    call, *family = (
        {
            "call_id": name,
            "parent_call_id": parent,
            "requested_at": AS_OF,
            "status": "REQUESTED" if name == "a" else "CANCELED",
            "is_changed": False,
            "logged_status": "REQUESTED" if name == "a" else "CANCELED",
        }
        for name, parent in parents.items()
    )
    with pytest.raises(ValueError, match=reason):
        demand_inputs._join_family([call], family)


def test_unclear_calls_are_not_guessed(conn):
    def check(reason):
        with pytest.raises(ValueError, match=reason):
            demand_inputs.read_calls(conn, make_ctx())
        conn.execute("truncate calls cascade")

    call = add_call(conn)
    conn.execute("update calls set status = 'CANCELED' where call_id = %s", (call,))
    check("CALL_HISTORY_MISMATCH")
    add_call(conn, size=5)
    check("CALL_INVALID")
    call = add_call(conn)
    conn.execute("delete from call_conditions where call_id = %s", (call,))
    check("CALL_INVALID")
    far = START + 120 * MINUTE  # 한쪽이 구간 밖이어도 함께 유효하면 거부한다
    for old, new in ((START, START), (far, START), (START, far)):
        add_call(conn, new, parent=add_call(conn, old))
        check("CALL_CHAIN_CONFLICT")
    add_zone(conn, "zone_near", "venue_b", OUTSIDE)
    call = add_call(conn)  # 희망 구역이 우리 행사장이면 가까운 다른 행사장과 무관하다
    assert load_ids(conn) == {call}
    add_call(conn, zone=None)
    check("CALL_VENUE_AMBIGUOUS")


def test_late_commits_are_awaited_without_blocking_them(conn, monkeypatch):
    with psycopg.connect(conn.info.dsn, password=conn.info.password) as writer:
        writer.execute("select 1")  # 아직 쓰지 않았어도 기준 시각 전에 시작했다
        as_of = conn.execute("select clock_timestamp()").fetchone()[0]
        ctx = make_ctx(as_of)
        with monkeypatch.context() as patch:
            patch.setattr(demand_inputs, "WAIT_SECONDS", 0)
            with pytest.raises(ValueError, match="CALL_WRITES_PENDING"):
                demand_inputs.read_calls(conn, ctx)
        call = add_call(writer, ctx["starts"][0], requested_at=as_of)
        timer = threading.Timer(0.3, writer.commit)
        timer.start()
        try:
            assert load_ids(conn, ctx) == {call}
        finally:
            timer.join()
        # 기준 시각 뒤에 시작한 트랜잭션은 기다리지 않는다
        writer.execute("select 1")
        monkeypatch.setattr(demand_inputs, "WAIT_SECONDS", 0)
        assert load_ids(conn, ctx) == {call}


def test_future_as_of_is_rejected(conn):
    now = conn.execute("select clock_timestamp()").fetchone()[0]
    with pytest.raises(ValueError, match="AS_OF_IN_FUTURE"):
        demand_inputs.read_calls(conn, make_ctx(now + 60 * MINUTE))


def test_edited_reservation_is_used_once_seen_before_as_of(conn):
    def read_now():
        return conn.execute("select clock_timestamp()").fetchone()[0]

    def check_unknown(as_of):
        with pytest.raises(ValueError, match="CALL_CHANGED_AFTER_AS_OF"):
            demand_inputs.read_calls(conn, make_ctx(as_of))

    # 다른 DB에서 오래 쓰는 트랜잭션은 이 판정과 무관하다
    with psycopg.connect(os.environ["DATABASE_URL"]) as other:
        other.execute("select pg_current_xact_id()")
        now = read_now()
        leaves_at = make_ctx(now)["starts"][1]
        call = add_call(conn, leaves_at, now - 60 * MINUTE)
        edit(conn, call, leaves_at)
        check_unknown(read_now())  # 언제 바꿨는지 모른다
        assert load_ids(conn, make_ctx(read_now())) == {call}
        # 배차가 같은 줄을 다시 써도 예약 내용은 그대로다
        conn.execute("update calls set state_version = state_version + 1")
        assert load_ids(conn, make_ctx(read_now())) == {call}
        as_of = read_now()
        edit(conn, call, leaves_at + 120 * MINUTE)  # 구간 밖으로 옮겨도 놓치지 않는다
        check_unknown(as_of)
        assert load_ids(conn, make_ctx(read_now())) == set()
