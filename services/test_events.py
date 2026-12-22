"""이벤트를 누구에게 보내나 (realtime), 무슨 푸시를 보내나 (worker_push)."""
import asyncio
import json
import time

import httpx


def test_realtime_sends_only_to_members_and_watchers():
    import realtime
    a1, a2, b, watcher = object(), object(), object(), object()
    realtime.by_user.update({"kakao:a": {a1, a2}, "kakao:b": {b}})
    realtime.watchers.add(watcher)
    try:
        assert realtime.targets({"type": "group.proposed", "users": ["kakao:a"]}) == {a1, a2, watcher}
        assert realtime.targets({"type": "x"}) == {watcher}
        realtime.drop(a1, {"sub": "kakao:a"})
        realtime.drop(a2, {"sub": "kakao:a"})
        assert "kakao:a" not in realtime.by_user  # 마지막 연결이 끊기면 사용자 칸도 지운다
    finally:
        realtime.by_user.clear()
        realtime.watchers.clear()


def test_push_messages():
    from worker_push import messages
    e = {"type": "group.proposed", "group_id": "g1", "users": ["kakao:a"], "expires_in": 60}
    [m] = messages(e, ["ExponentPushToken[a]"])
    assert (m["to"], m["body"], m["data"]["group_id"]) == ("ExponentPushToken[a]", "60초 안에 확정해 주세요.", "g1")
    assert messages({"type": "driver.location"}, ["ExponentPushToken[a]"]) == []


class FakeDb:
    """사용자 'u<n>'의 푸시 주소는 'T[u<n>]'."""
    def connection(self): return self
    async def __aenter__(self): return self
    async def __aexit__(self, *a): pass

    async def execute(self, sql, params):
        self.rows = [(u, f"T[{u}]") for u in params[0]]
        return self

    async def fetchall(self): return self.rows


class FakeRedis:
    def __init__(self): self.acked = []
    async def xack(self, stream, group, *ids): self.acked += ids


def entry(n, users, age=0, **e):
    e = {"type": "group.proposed", "group_id": f"g{n}", "users": users, "expires_in": 60, **e}
    return f"{int((time.time() - age) * 1000)}-{n}", {"data": json.dumps(e)}


def push(entries, answer):
    """entries를 처리하고 (Expo에 간 요청별 받는 사람, 끝났다고 표시한 이벤트)를 돌려준다."""
    from worker_push import process
    calls, r = [], FakeRedis()

    def expo(req):
        calls.append([m["to"] for m in json.loads(req.content)])
        return httpx.Response(answer(calls))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(expo)) as http:
            await process(r, FakeDb(), http, entries)
    asyncio.run(run())
    return calls, r.acked


def test_push_sends_groups_together_and_skips_expired():
    entries = [entry(1, ["u1", "u2"]), entry(2, ["u3"]), entry(3, ["u4"], age=61), entry(4, ["u5"], age=61, type="group.confirmed")]
    calls, acked = push(entries, lambda calls: 200)
    assert calls == [["T[u1]", "T[u2]", "T[u3]", "T[u5]"]]  # 만료된 제안(u4)은 버리고, 늦은 확정은 보낸다
    assert acked == [i for i, _ in entries]


def test_push_one_bad_token_does_not_block_other_groups():
    entries = [entry(1, ["u1"]), entry(2, ["bad"]), entry(3, ["u3"])]
    calls, acked = push(entries, lambda calls: 400 if "T[bad]" in calls[-1] else 200)
    assert calls[1:] == [["T[u1]"], ["T[bad]"], ["T[u3]"]]
    assert acked == [entries[0][0], entries[2][0]]


def test_push_retries_soon_when_expo_is_busy(monkeypatch):
    import worker_push
    monkeypatch.setattr(worker_push, "RETRY_WAITS", (0, 0))
    entries = [entry(1, ["u1"])]
    calls, acked = push(entries, lambda calls: 429 if len(calls) == 1 else 200)
    assert (len(calls), acked) == (2, [entries[0][0]])
    calls, acked = push(entries, lambda calls: 503)
    assert (len(calls), acked) == (3, [])  # 계속 안 되면 남겨 두고 60초 뒤 다시
