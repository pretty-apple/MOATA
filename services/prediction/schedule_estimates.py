from datetime import timedelta

SUPPORTED = ("BASEBALL", "CONCERT")
RUNTIME = {"BASEBALL": timedelta(minutes=185), "CONCERT": timedelta(minutes=180)}
SOLD = {
    "FC001247-01": 0.653,
    "FC001247-02": 0.644,
    "FC001247-03": 0.937,
    "FC002049-01": 0.483,
    "FC001837-02": 0.486,
}
BASEBALL_FANS = {23750: 21734, 18000: 17542}
SMALL_SHOWS = {"FC001247-04": 0.257, "FC001247-05": 0.241}
PARK_HALLS = "FC001247-"
JAMSIL_HALLS = {"FC002049-01", "FC001837-02"}
JAMSIL_LATE, JAMSIL_BELOW = timedelta(minutes=30), timedelta(minutes=200)
LATE, LATE_BELOW = timedelta(minutes=45), timedelta(minutes=150)
LONGEST = timedelta(hours=4)
BEFORE_END, AFTER_END = timedelta(hours=1), timedelta(hours=2)
SLOT = timedelta(minutes=5)


def fill(sessions: list[dict]) -> list[dict]:
    return [_fill(s) for s in sessions]


def _fill(session: dict) -> dict:
    kind = "CONCERT" if session["kind"] == "FAN_MEETING" else session["kind"]
    hall = session["kopis_hall_id"]
    sold = SOLD.get(hall)
    if kind == "OTHER" and hall in SMALL_SHOWS:
        kind, sold = "CONCERT", SMALL_SHOWS[hall]
    filled = {**session, "kind": kind, "estimated": []}
    if session["expected_end_at"] is None and kind in RUNTIME:
        filled["expected_end_at"] = session["starts_at"] + RUNTIME[kind]
        filled["estimated"].append("expected_end_at")
    elif delay := _delay(session):
        filled["expected_end_at"] += delay
        filled["estimated"].append("expected_end_at")
    capacity = session["capacity"]
    if session["attendance"] is None:
        previous = session.get("previous_attendance")
        if previous:
            filled["attendance"] = previous
        elif kind == "CONCERT" and capacity and sold:
            filled["attendance"] = round(capacity * sold)
        elif kind == "BASEBALL":
            filled["attendance"] = BASEBALL_FANS.get(capacity)
        if filled["attendance"] is not None:
            filled["estimated"].append("attendance")
    return filled


def _delay(session: dict) -> timedelta:
    if session["kind"] not in ("CONCERT", "FAN_MEETING") or session["expected_end_at"] is None:
        return timedelta()
    hall = session["kopis_hall_id"] or ""
    runtime = session["expected_end_at"] - session["starts_at"]
    if session["kind"] == "CONCERT" and hall in JAMSIL_HALLS and runtime < JAMSIL_BELOW:
        return JAMSIL_LATE
    if hall.startswith(PARK_HALLS) and runtime < LATE_BELOW:
        return LATE
    return timedelta()


def is_near(session: dict, starts: list) -> bool:
    end = session.get("confirmed_end_at") or session["expected_end_at"]
    first = end - BEFORE_END if end else session["starts_at"]
    last = (end or session["starts_at"] + LONGEST) + AFTER_END
    return first < starts[-1] + SLOT and last > starts[0]


def is_estimated(sessions: list[dict], starts: list) -> bool:
    return any(s["estimated"] and is_near(s, starts) for s in sessions)


def drop_unsupported(sessions: list[dict], starts: list) -> list[dict]:
    unsupported = [s for s in sessions if s["kind"] not in SUPPORTED]
    if any(is_near(s, starts) for s in unsupported):
        raise ValueError("EVENT_KIND_UNSUPPORTED")
    return [s for s in sessions if s not in unsupported]
