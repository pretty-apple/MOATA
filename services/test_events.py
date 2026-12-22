"""이벤트를 누구에게 보내나 (realtime), 무슨 푸시를 보내나 (worker_push)."""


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
