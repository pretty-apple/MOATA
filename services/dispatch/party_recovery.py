from datetime import datetime, timedelta

REMATCH_WINDOW = timedelta(minutes=5)


def options(state: dict, now: datetime) -> dict:
    """state = {is_representative, is_trip_active, has_boarded, arrived_at, canceled_at, wait_limits}"""
    if not (state["is_representative"] and state["is_trip_active"]) or state["has_boarded"] or state["canceled_at"] > now:
        return {"choices": [], "decide_by": None}
    choices, decide_by, limits = [], None, state["wait_limits"]
    if state["arrived_at"] is None and limits and None not in limits:
        until = min(state["canceled_at"] + REMATCH_WINDOW, *limits)
        if now < until:
            choices, decide_by = ["REMATCH_WITH_CAP"], until
    return {"choices": [*choices, "DEPART_WITH_REMAINING", "CANCEL_FREE"], "decide_by": decide_by}


def check_decision(state: dict, now: datetime, body: dict, *, state_version: int, headcount: int, cap_krw: int | None) -> str | None:
    if not state["is_representative"]:
        return "NOT_CALL_REPRESENTATIVE"
    if type(body["state_version"]) is not int or body["state_version"] != state_version:
        return "STATE_VERSION_CONFLICT"
    if body["decision"] not in options(state, now)["choices"]:
        return "RECOVERY_OPTION_UNAVAILABLE"
    confirmed = body["confirmed_headcount"], body["confirmed_cap_krw"]
    if any(isinstance(v, bool) for v in confirmed) or confirmed != (headcount, cap_krw):
        return "RECOVERY_OPTION_UNAVAILABLE"
    return None
