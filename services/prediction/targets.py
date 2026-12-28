"""분 자료와 통과 원장에서 입력 집계와 5·10분 정답을 만든다. 표준 라이브러리만 쓴다.

경계는 하나로 고정한다. 신규 (t,u], 미탑승은 u, 통과는 [u,u+60) 진입 집단이다.
"""

from .contract import HORIZONS, calculate_median_seconds, get_seconds_between, shift_utc

MISSING_ROW = "INCOMPLETE_LEDGER"


def index_by_minute(rows, zone):
    result = {}
    for row in rows:
        if row["zone_id"] == zone:
            if row["bucket_at"] in result:
                raise ValueError(f"분 자료 중복 {zone} {row['bucket_at']}")
            result[row["bucket_at"]] = row
    return result


def sum_minutes(index, t, minutes, field):
    """Sum of the last ``minutes`` rows ending at t, or None if any row is absent."""
    values = []
    for k in range(minutes):
        row = index.get(shift_utc(t, -60 * k))
        if row is None or row[field] is None:
            return None
        values.append(row[field])
    return sum(values)


def build_zone_inputs(index, t):
    return dict(
        new_people_5m=sum_minutes(index, t, 5, "new_people"),
        new_people_15m=sum_minutes(index, t, 15, "new_people"),
        boarded_people_5m=sum_minutes(index, t, 5, "boarded_people"),
    )


def build_zone_labels(index, t, horizons=HORIZONS):
    """{column: value or None}. None means that the needed minutes were not observed."""
    result = {}
    for h in horizons:
        u = shift_utc(t, 60 * h)
        result[f"y_new_people_{h}m"] = sum_minutes(index, u, h, "new_people")
        result[f"y_waiting_people_{h}m"] = (
            index[u]["waiting_people"] if u in index else None
        )
    return result


def build_zone_target(minutes, zone, t):
    index = index_by_minute(minutes, zone)
    return dict(build_zone_inputs(index, t), **build_zone_labels(index, t))


def select_known_passages(passages, t):
    """What is known at t: later entries do not exist, later exits are still open."""
    result = []
    for row in passages:
        if row["entered_at"] <= t:
            left, closed = row["exited_at"], row.get("closed_at")
            known = dict(row, exited_at=left if left and left <= t else None)
            if closed and closed > t or not closed and "outcome" in row:
                known.update(closed_at=None, outcome="RIGHT_CENSORED")
            result.append(known)
    return result


def is_inside(row):
    return not (row["exited_at"] or row.get("closed_at"))


def build_road_inputs(passages, entrance, t, sensor=True):
    """Cars inside now and the median of trips completed in (t-300, t]."""
    if not sensor:
        return dict(
            entering_vehicle_count=None,
            observed_travel_seconds=None,
            completed_count_5m=None,
        )
    rows = [
        r for r in select_known_passages(passages, t) if r["entrance_id"] == entrance
    ]
    since = shift_utc(t, -300)
    done = [
        get_seconds_between(r["entered_at"], r["exited_at"])
        for r in rows
        if r["exited_at"]
        and r["exited_at"] > since
        and r.get("outcome", "COMPLETED") == "COMPLETED"
    ]
    return dict(
        entering_vehicle_count=sum(map(is_inside, rows)),
        observed_travel_seconds=calculate_median_seconds(done),
        completed_count_5m=len(done),
    )


def build_travel_label(passages, entrance, u, sensor=True):
    """Dict with value, reason, n_entered, n_completed and ready_at of the cohort [u,
    u+60).
    """
    end = shift_utc(u, 60)
    if not sensor:
        return dict(
            value=None,
            reason="SENSOR_GAP",
            n_entered=None,
            n_completed=None,
            ready_at=None,
        )
    rows = [
        r
        for r in passages
        if r["entrance_id"] == entrance and u <= r["entered_at"] < end
    ]
    done, reason = [], None
    for r in rows:
        outcome = r.get("outcome") or (
            "COMPLETED" if r["exited_at"] else "RIGHT_CENSORED"
        )
        if outcome == "COMPLETED":
            done.append(get_seconds_between(r["entered_at"], r["exited_at"]))
        else:
            reason = reason or outcome
    if not rows:
        reason = "NO_ENTRANTS"
    ready = max([end, *(r["exited_at"] for r in rows if r["exited_at"])])
    return dict(
        value=None if reason else calculate_median_seconds(done),
        reason=reason,
        n_entered=len(rows),
        n_completed=len(done),
        ready_at=None if reason and rows else ready,
    )


def build_entrance_target(passages, entrance, t, sensor=True):
    now = build_road_inputs(passages, entrance, t, sensor)
    now.pop("completed_count_5m")
    for h in HORIZONS:
        now[f"y_travel_seconds_{h}m"] = build_travel_label(
            passages, entrance, shift_utc(t, 60 * h), sensor
        )["value"]
    return now
