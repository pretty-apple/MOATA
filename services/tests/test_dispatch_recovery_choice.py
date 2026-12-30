"""#295 재탐색 선택을 기존 복구 API에 잇는다. 실행기가 없으면 지금 동작 그대로다. DB를 쓰지 않는다."""
import asyncio
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from core.http import ApiError
from dispatch import recovery_api
from dispatch import repository as repo

NOW = datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc)


def state(**changes):
    return {"is_representative": True, "is_trip_active": True, "has_boarded": False, "arrived_at": None,
            "canceled_at": NOW - timedelta(minutes=1), "wait_limits": [NOW + timedelta(minutes=10)], "is_pickup_failed": False} | changes


def names(cap=30000, now=NOW, **changes):
    return recovery_api._choices(state(**changes), now, cap, is_decided=False)


@pytest.fixture(autouse=True)
def switches_off(monkeypatch):
    """돌리는 곳의 환경 변수에 흔들리지 않게 한다."""
    switch(monkeypatch, None, None)


def switch(monkeypatch, *values):
    for name, value in zip(("DISPATCH_ENABLED", "DISPATCH_REMATCH_ENABLED"), values, strict=True):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


@pytest.fixture
def connected():
    done = []

    async def rematch(conn, call_id, found):
        done.append((call_id, found["trip_id"]))
    recovery_api.connect_rematch(rematch)
    yield done
    recovery_api.connect_rematch(None)


def test_without_an_executor_rematch_is_not_offered():
    assert names() == ["DEPART_WITH_REMAINING", "FREE_CANCEL"]


def test_with_an_executor_rematch_is_offered(connected):
    assert names() == ["REMATCH", "DEPART_WITH_REMAINING", "FREE_CANCEL"]


@pytest.mark.parametrize("kw", [
    {"cap": None}, {"arrived_at": NOW}, {"canceled_at": NOW - timedelta(minutes=5)}, {"wait_limits": [NOW]},
    {"wait_limits": [None]},
], ids=["상한 모름", "기사 도착", "취소 5분 정각", "최초 마감 정각", "마감 없음"])
def test_rematch_needs_its_grounds(connected, kw):
    assert "REMATCH" not in names(**kw)


def test_rematch_is_open_just_before_the_deadline(connected):
    assert "REMATCH" in names(now=NOW + timedelta(minutes=4) - timedelta(seconds=1))


@pytest.mark.parametrize("kw", [{"is_representative": False}, {"has_boarded": True}], ids=["대표 아님", "탑승 뒤"])
def test_nothing_is_offered_to_others_or_after_boarding(connected, kw):
    assert names(**kw) == []


def test_a_saved_choice_closes_the_others(connected):
    assert recovery_api._choices(state(), NOW, 30000, is_decided=True) == []


def call_after(monkeypatch, status="REQUESTED", left=True, version=8):
    async def row(conn, query, *args):
        if "from trip_parties" in query:
            return None if left else {"?column?": 1}
        return {"status": status, "state_version": version}
    monkeypatch.setattr(repo, "row", row)
    return asyncio.run(recovery_api._rematched(None, "C-1", {"trip_id": "T-1", "state_version": 7}))


def test_success_is_what_the_call_says_afterwards(connected, monkeypatch):
    assert call_after(monkeypatch) == "REQUESTED" and connected == [("C-1", "T-1")]


@pytest.mark.parametrize("kw", [{"status": "CONFIRMED"}, {"status": "UNMATCHED"}, {"left": False}, {"version": 7}],
                         ids=["그대로", "끝남", "배정 남음", "버전 그대로"])
def test_an_unreleased_call_is_not_reported_as_success(connected, monkeypatch, kw):
    with pytest.raises(ApiError) as e:  # once의 트랜잭션이 되돌려 결정만 남지 않는다
        call_after(monkeypatch, **kw)
    assert e.value.error == "RECOVERY_OPTION_UNAVAILABLE"


def decide(monkeypatch, body, options):
    """잠금 안의 조회를 대신하고 결정 요청을 그대로 태운다."""
    async def trip_of(conn, user, call_id):
        return {"trip_id": "T-1", "state_version": 7, "agreed_cap": 30000, "status_of_call": "CONFIRMED"}

    async def facts(conn, found, call_id):
        return state(), {"options": options, "remaining_passenger_count": 1}

    async def clock(conn):
        return NOW

    async def nothing(*args):
        return None

    async def once(conn, user, key, request_hash, work):
        return await work()

    class Db:
        def connection(self):
            class Held:
                async def __aenter__(_):
                    return object()

                async def __aexit__(_, *args):
                    return False
            return Held()
    for target, name, fake in ((recovery_api, "_trip_of", trip_of), (recovery_api, "_state", facts), (recovery_api, "once", once),
                               (recovery_api, "fingerprint", nothing), (recovery_api, "ok", lambda r, data, message: data),
                               (repo, "clock", clock), (repo, "lock", nothing)):
        monkeypatch.setattr(target, name, fake)
    monkeypatch.setattr(recovery_api, "db", Db())
    return asyncio.run(recovery_api.decide(None, "U-1", "C-1", None, recovery_api.Decision(**body)))


def test_the_app_sends_only_the_choice_and_version(connected, monkeypatch):
    async def rematched(conn, call_id, found):
        return "REQUESTED"
    monkeypatch.setattr(recovery_api, "_rematched", rematched)
    data = decide(monkeypatch, {"state_version": 7, "decision": "REMATCH"}, ["REMATCH"])
    assert data == {"call_id": "C-1", "trip_id": "T-1", "decision": "REMATCH", "call_status": "REQUESTED"}


@pytest.mark.parametrize("body, options, error", [
    ({"state_version": 6, "decision": "REMATCH"}, ["REMATCH"], "STATE_VERSION_CONFLICT"),
    ({"state_version": 7, "decision": "REMATCH"}, ["FREE_CANCEL"], "RECOVERY_OPTION_UNAVAILABLE"),
], ids=["옛 버전", "내지 않은 선택"])
def test_a_stale_or_unoffered_choice_runs_nothing(connected, monkeypatch, body, options, error):
    with pytest.raises(ApiError) as e:
        decide(monkeypatch, body, options)
    assert e.value.error == error and connected == []


CALL_ROW, REMATCH = "select status, state_version from calls", {"state_version": 7, "decision": "REMATCH"}


class Keys:
    """once가 쓰는 만큼만 흉내 낸 연결. 실패하면 키도 되돌린다. 동시 요청의 잠금은 실제 DB에서만 확인할 수 있다."""
    def __init__(self):
        self.saved, self.written = {}, []

    @asynccontextmanager
    async def transaction(self):
        before = dict(self.saved)
        try:
            yield
        except BaseException:
            self.saved = before
            raise

    async def execute(self, query, values=()):
        if "idempotency_keys" not in query:
            return self.written.append((query, values))
        if query.startswith("insert"):
            user, key, request_hash = values
            is_new = (user, key) not in self.saved
            self.saved.setdefault((user, key), [request_hash, None])
            return SimpleNamespace(rowcount=int(is_new))
        if query.startswith("update"):
            self.saved[values[1:]][1] = values[0].obj
            return None

        async def fetchone():
            return tuple(self.saved[values])
        return SimpleNamespace(fetchone=fetchone)


def serve(monkeypatch, now=NOW, **changes):
    """선택지 계산과 중복 요청 방지는 실제 코드를 쓰고, DB의 답만 대신한다."""
    found = {"trip_id": "T-1", "trip_party_id": "TP-1", "status": "ASSIGNED", "status_of_call": "CONFIRMED", "state_version": 7, "agreed_cap": 30000,
             "current_rep_id": "P-1", "participant_id": "P-1", "wait_limit_at": NOW + timedelta(minutes=10)} | changes
    answers = {"max(y.left_at)": {"at": NOW - timedelta(minutes=1)}, "min(arrived_at)": {"at": None}, "x.status = 'BOARDED'": None,
               "count(*)": {"n": 1}, "event_type = 'DEPART_WITH_REMAINING'": None,
               "from trips t join shifts s using (shift_id) where t.trip_id = %s": None,  # 승차장 변경 실패(#364)가 아니다
               CALL_ROW: {"status": "CONFIRMED", "state_version": 7}, "select 1 from trip_parties": None}
    keys = Keys()

    async def row(conn, query, *args):
        return next(answer for part, answer in answers.items() if part in query)

    async def trip_of(conn, user, call_id):
        if answers[CALL_ROW]["status"] != "CONFIRMED":
            raise ApiError(409, "ASSIGNMENT_NOT_READY", "")
        return dict(found)

    async def clock(conn):
        return now

    async def lock(conn):
        return None

    @asynccontextmanager
    async def connection():
        yield keys
    for target, name, fake in ((repo, "row", row), (repo, "clock", clock), (repo, "lock", lock), (recovery_api, "_trip_of", trip_of),
                               (recovery_api, "ok", lambda r, data, message: data), (recovery_api, "db", SimpleNamespace(connection=connection))):
        monkeypatch.setattr(target, name, fake)

    def send(body, key="K-1"):
        async def body_hash(request):
            return repr(sorted(body.items()))
        monkeypatch.setattr(recovery_api, "fingerprint", body_hash)
        return asyncio.run(recovery_api.decide(None, "U-1", "C-1", key, recovery_api.Decision(**body)))
    return SimpleNamespace(send=send, answers=answers, keys=keys, shown=lambda: asyncio.run(recovery_api._state(keys, found, "C-1"))[1])


def test_the_deadline_is_the_earlier_of_five_minutes_and_the_first_limit(connected, monkeypatch):
    assert serve(monkeypatch).shown()["decide_by"] == "2026-12-29T08:04:00Z"
    assert serve(monkeypatch, wait_limit_at=NOW + timedelta(minutes=2)).shown()["decide_by"] == "2026-12-29T08:02:00Z"


def test_the_deadline_is_only_for_rematch(connected, monkeypatch):
    late = serve(monkeypatch, now=NOW + timedelta(minutes=4))
    assert (late.shown()["options"], late.shown()["decide_by"]) == (["DEPART_WITH_REMAINING", "FREE_CANCEL"], None)
    with pytest.raises(ApiError) as e:
        late.send(REMATCH)
    assert e.value.error == "RECOVERY_OPTION_UNAVAILABLE" and connected == []
    asked = {"state_version": 7, "decision": "DEPART_WITH_REMAINING", "confirmed_headcount": 1, "confirmed_cap_krw": 30000}
    assert late.send(asked)["call_status"] == "CONFIRMED"
    assert [q.split(" ")[0] for q, _ in late.keys.written] == ["insert", "update"]


def test_without_an_executor_rematch_is_refused_and_nothing_is_kept(monkeypatch):
    server = serve(monkeypatch)
    assert (server.shown()["options"], server.shown()["decide_by"]) == (["DEPART_WITH_REMAINING", "FREE_CANCEL"], None)
    with pytest.raises(ApiError) as e:
        server.send(REMATCH)
    assert e.value.error == "RECOVERY_OPTION_UNAVAILABLE" and server.keys.saved == {} and server.keys.written == []


def test_only_the_representative_may_choose(connected, monkeypatch):
    server = serve(monkeypatch, current_rep_id="P-2")
    assert (server.shown()["options"], server.shown()["decide_by"]) == ([], None)
    with pytest.raises(ApiError) as e:
        server.send(REMATCH)
    assert e.value.error == "NOT_CALL_REPRESENTATIVE" and connected == []


def test_a_failed_pickup_change_comes_before_rematch(connected, monkeypatch):
    """실행기가 있고 기한 안에 상대가 취소했어도 승차장 변경 실패(#364)가 먼저다. 실패 판정만 대신한다."""
    server, other = serve(monkeypatch), serve(monkeypatch, current_rep_id="P-2")
    before = server.shown()
    assert "REMATCH" in before["options"] and before["decide_by"] == "2026-12-29T08:04:00Z"

    async def is_failed(conn, trip_id, call_id, now):
        return (trip_id, call_id, now) == ("T-1", "C-1", NOW)
    monkeypatch.setattr(recovery_api.pickup_change_failure, "is_failed", is_failed)
    for shown, options in ((server.shown(), ["FREE_CANCEL"]), (other.shown(), [])):
        assert (shown["situation"], shown["options"], shown["decide_by"]) == ("PICKUP_CHANGE_FAILED", options, None)
    server = serve(monkeypatch)  # 요청은 대표의 배정으로 보낸다
    with pytest.raises(ApiError) as e:
        server.send(REMATCH)
    assert (e.value.status_code, e.value.error) == (409, "RECOVERY_OPTION_UNAVAILABLE")
    assert connected == [] and server.keys.saved == {} and server.keys.written == []


def test_the_same_key_and_body_runs_once(connected, monkeypatch):
    server, ran = serve(monkeypatch), []

    async def release(conn, call_id, found):
        ran.append(call_id)
        if len(ran) == 1:
            raise RuntimeError
        server.answers[CALL_ROW] = {"status": "REQUESTED", "state_version": 8}
    recovery_api.connect_rematch(release)
    with pytest.raises(RuntimeError):
        server.send(REMATCH)
    assert server.keys.saved == {}  # 실패한 시도는 키를 남기지 않아 같은 키로 다시 보낼 수 있다
    first = server.send(REMATCH)
    assert first["call_status"] == "REQUESTED"
    assert server.send(REMATCH) == first and ran == ["C-1", "C-1"]  # 배정이 풀린 뒤의 재전송도 처음 답을 받는다
    for body, key, error in (({"state_version": 7, "decision": "FREE_CANCEL"}, "K-1", "IDEMPOTENCY_KEY_REUSED"),
                             (REMATCH, "K-2", "ASSIGNMENT_NOT_READY")):
        with pytest.raises(ApiError) as e:
            server.send(body, key)
        assert e.value.error == error
    assert len(ran) == 2


def install(monkeypatch, **names):
    """dispatch.rematch(#386)가 없는 브랜치에서도 돌게 그 자리를 대신한다."""
    module = ModuleType("dispatch.rematch")
    vars(module).update(names)
    monkeypatch.setitem(sys.modules, "dispatch.rematch", module)


def read_options(monkeypatch):
    async def read(*args):
        return {"is_representative_absent": False, "can_take_over": False}
    if hasattr(recovery_api, "recovery"):  # 대표 승계(trips.recovery)가 없는 브랜치에서는 대신할 조회도 없다
        monkeypatch.setattr(recovery_api.recovery, "read", read)
    return asyncio.run(recovery_api.read_options(None, "U-1", "C-1"))["options"]


def test_both_switches_connect_the_executor_for_reading_and_deciding(monkeypatch):
    server, ran = serve(monkeypatch), []

    async def recover(conn, call_id, found):
        ran.append((conn, call_id, found["trip_id"], found["participant_id"], found["state_version"]))
        server.answers[CALL_ROW] = {"status": "REQUESTED", "state_version": 8}
    install(monkeypatch, recover=recover)
    switch(monkeypatch, "1", "1")
    assert read_options(monkeypatch) == ["REMATCH", "DEPART_WITH_REMAINING", "FREE_CANCEL"] and ran == []
    first = server.send(REMATCH)
    assert first["call_status"] == "REQUESTED" and server.send(REMATCH) == first
    assert ran == [(server.keys, "C-1", "T-1", "P-1", 7)]  # 선택 요청의 연결로 한 번만 부른다
    assert recovery_api._rematch is None


@pytest.mark.parametrize("values", [
    (None, None), ("1", None), (None, "1"), ("1", "0"), ("0", "1"), ("1", ""), ("1", "true"), ("true", "1"), ("1", " 1"), ("1", "01"),
])
def test_any_other_switch_value_neither_offers_nor_runs(monkeypatch, values):
    server, ran = serve(monkeypatch), []

    async def recover(conn, call_id, found):
        ran.append(call_id)
    install(monkeypatch, recover=recover)
    switch(monkeypatch, *values)
    refuses_rematch(monkeypatch, server)
    assert ran == []


def refuses_rematch(monkeypatch, server):
    assert read_options(monkeypatch) == ["DEPART_WITH_REMAINING", "FREE_CANCEL"]
    with pytest.raises(ApiError) as e:
        server.send(REMATCH)
    assert e.value.error == "RECOVERY_OPTION_UNAVAILABLE" and server.keys.saved == {}


@pytest.mark.parametrize("has_module", [False, True], ids=["모듈 없음", "함수 없음"])
def test_switches_without_the_executor_code_keep_the_other_choices(monkeypatch, has_module):
    if has_module:
        install(monkeypatch)
    else:
        monkeypatch.setitem(sys.modules, "dispatch.rematch", None)  # import하면 ModuleNotFoundError가 난다
    switch(monkeypatch, "1", "1")
    refuses_rematch(monkeypatch, serve(monkeypatch))


def test_an_injected_executor_comes_first_and_can_be_released(monkeypatch):
    async def given(conn, call_id, found):
        return None

    async def recover(conn, call_id, found):
        return None
    monkeypatch.setattr(recovery_api, "_rematch", None)  # 끝나면 되돌린다
    install(monkeypatch, recover=recover)
    recovery_api.connect_rematch(given)
    assert recovery_api._executor() is given  # 직접 이은 것은 스위치를 보지 않는다
    switch(monkeypatch, "1", "1")
    assert recovery_api._executor() is given
    recovery_api.connect_rematch(None)
    assert recovery_api._executor() is recover and recovery_api._rematch is None
    switch(monkeypatch, "1", None)
    assert recovery_api._executor() is None  # 앞에서 찾은 것을 기억하지 않는다


def test_an_executor_released_after_the_check_is_a_refusal(monkeypatch):
    with pytest.raises(ApiError) as e:
        call_after(monkeypatch)
    assert e.value.error == "RECOVERY_OPTION_UNAVAILABLE"


def test_the_api_loads_without_the_executor_module():
    code = "import sys; sys.modules['dispatch.rematch'] = None; import dispatch.recovery_api"
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(recovery_api.__file__).parents[1], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_the_real_executor_is_the_one_connected(monkeypatch):
    switch(monkeypatch, "1", "1")
    if find_spec("dispatch.rematch") is None:  # #386이 없는 브랜치. 파일이 있는데 import가 깨지면 아래에서 그대로 실패한다
        assert recovery_api._executor() is None
        refuses_rematch(monkeypatch, serve(monkeypatch))
    else:
        from dispatch.rematch import recover
        assert recovery_api._executor() is recover
