import asyncio

from dispatch import recovery


def ports(queue, fail=(), defer=(), asked=None):
    calls, asked = [], {} if asked is None else asked

    async def close_expired():
        calls.append("A")
        if "A" in fail:
            raise RuntimeError
        return 1

    async def settle():
        calls.append("B")
        return 2

    async def pending(after, limit):
        return [i for i in queue if i > after][:limit]

    async def supply(proposal_id):
        if proposal_id in fail:
            raise TimeoutError
        return {}

    async def consume(proposal_id, given):
        calls.append(proposal_id)
        return None if proposal_id in defer else proposal_id
    async def pending_follow_ups(after, limit):
        return [(i, 1, n) for i, n in sorted(asked.items()) if i > after and n < 3][:limit]

    async def open_attempt(proposal_id, version, last_no, given):
        calls.append(f"{proposal_id}#{last_no + 1}")
        asked[proposal_id] = last_no + 1
        return {"attempt_no": last_no + 1}
    return recovery.Ports(close_expired, settle, pending, supply, consume, pending_follow_ups, open_attempt), calls


def test_expiry_order_and_isolation():
    p, calls = ports([])
    assert asyncio.run(recovery.expire(p)) == 3 and calls == ["A", "B"]
    p, calls = ports([], fail={"A"})
    assert asyncio.run(recovery.expire(p)) == 2 and calls == ["A", "B"]


def test_failed_and_deferred_do_not_block_or_count():
    p, _ = ports(["p1", "p2", "p3"], fail={"p1"}, defer={"p2"})
    assert asyncio.run(recovery.hand_off(p)) == (["p3"], "p3")


def test_cursor_moves_past_held_items_and_wraps():
    p, _ = ports(["p1", "p2", "p3"], defer={"p1", "p2"})

    async def main():
        first = await recovery.hand_off(p, "", 2)
        second = await recovery.hand_off(p, first[1], 2)
        third = await recovery.hand_off(p, second[1], 2)
        return first, second, third
    assert asyncio.run(main()) == (([], "p2"), (["p3"], "p3"), ([], "p2"))


def test_one_round_in_order():
    p, calls = ports(["p1"], asked={"p2": 1})
    assert asyncio.run(recovery.run_once(p)) == ("p1", "p2")
    assert calls == ["A", "B", "p1", "p2#2"]


def test_restart_continues_from_stored_attempts():
    asked = {"p1": 1, "p2": 3}
    for _ in range(3):
        p, calls = ports([], asked=asked)
        asyncio.run(recovery.run_once(p))
    assert asked == {"p1": 3, "p2": 3} and calls == ["A", "B"]


def test_follow_up_failure_does_not_block():
    p, _ = ports([], fail={"p1"}, asked={"p1": 1, "p2": 1})
    assert asyncio.run(recovery.follow_up(p)) == ({"p2": {"attempt_no": 2}}, "p2")
