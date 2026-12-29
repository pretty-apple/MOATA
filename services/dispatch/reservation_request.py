"""#347이 확보한 예약 제안에서 다음 기사 요청을 어떻게 할지 보는 읽기 전용 판정 (#348).

탐색 창은 [opens_at, 예약 시각 T)이며 저장된 분 내림 대기 한도로 닫지 않는다. 확보·견적 기한은 늘리지 않는다.
DB를 읽거나 쓰지 않는다. 부르는 쪽이 잠금 안에서 읽어 넘기고 결과를 저장한다. 최초 미배정 무료 종료는 #337, 수락 확정은 #349다.

hold = {"proposal_id", "status", "call_id", "version", "dispatch_generation", "scheduled_at", "taxi_type", "seat_count",
        "zone_id", "expires_at", "quote_valid_until", "bay_status", "bay_expires_at"}  # 확보할 때의 근거와 지금 칸
reservation = {"status", "call_id", "version", "dispatch_generation", "scheduled_at", "taxi_type", "seat_count"}  # 지금 저장된 값
attempts = [{"attempt_no", "driver_id", "expires_at", "closed_at", "decision"}], drivers = repository.load_drivers, supply = {"etas"}
"""
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import NamedTuple

from dispatch import rules

TAXI_TYPES = ("MEDIUM", "DELUXE")
SAME = ("call_id", "version", "dispatch_generation", "scheduled_at", "taxi_type", "seat_count")
WAITING = ("REQUESTED", "PROVISIONAL")
DECISIONS = (None, "ACCEPTED", "DECLINED")


class Turn(NamedTuple):
    # ASK(새 요청), KEEP(열린 요청 유지), DEFER(근거가 모일 때까지), RELEASE(요청·점유 정리), HANDOFF(#349), STOP(다른 경로 소유), HOLD(손상)
    action: str
    reason: str | None
    shift_id: str | None = None
    attempt_no: int | None = None
    respond_by: datetime | None = None
    closes: int | None = None  # 함께 시간 초과로 닫을 차례


def read_hold(p: Mapping) -> tuple[dict, dict, list] | None:
    """repository.load_current의 예약 제안을 next_turn의 (hold, reservation, attempts)로 옮긴다. 예약이 아니거나 근거가 빠지면 None이다.

    확보 때의 값은 snapshot에서, 지금 값은 호출에서 읽어 서로 채우지 않는다. 대기 중인 호출은 이 제안이 쥐고 있고
    확보 때의 배차 세대와 칸이 그대로여야 읽는다. 취소처럼 끝난 호출은 next_turn이 풀도록 넘긴다.
    """
    try:
        return _read_hold(p)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def _read_hold(p):
    (call_id, was), = p["snapshot"]["calls"].items()
    call, bay = p["calls"][call_id], p["reservation"]
    scheduled_at, seats = datetime.fromisoformat(was["scheduled_at"]), p["snapshot"]["seat_count"]
    generation = was["dispatch_generation"]
    held = ("PROVISIONAL", p["proposal_id"], generation)
    spot = (p["snapshot"]["bay_id"], seats, scheduled_at, scheduled_at + timedelta(seconds=p["snapshot"]["stop_seconds"]))  # find_change와 같은 대조
    if (type(generation) is not int or p["rep_by"] is not None or call["mode"] != "SOLO" or set(p["offers"]) != {call_id}
            or p["pickup_at"] != scheduled_at
            or call["status"] in WAITING and ((call["status"], call["active_proposal_id"], call["dispatch_generation"]) != held
                                              or (bay["bay_id"], bay["seat_count"], bay["start_at"], bay["end_at"]) != spot)):
        return None
    hold = {"proposal_id": p["proposal_id"], "status": p["status"], "call_id": call_id, "version": was["version"],
            "dispatch_generation": generation, "scheduled_at": scheduled_at, "taxi_type": was["taxi_type"], "seat_count": seats,
            "zone_id": p["zone_id"], "expires_at": p["expires_at"], "quote_valid_until": p["quote_until"],
            "bay_status": bay["status"], "bay_expires_at": bay["expires_at"]}
    reservation = {"status": call["status"], "call_id": call["call_id"], "version": call["version"],
                   "dispatch_generation": call["dispatch_generation"], "scheduled_at": call["scheduled_at"],
                   "taxi_type": call["limits"]["taxi_type"], "seat_count": call["limits"]["headcount"]}
    return hold, reservation, list(p["attempts"])


def next_turn(hold: Mapping, reservation: Mapping, window: Mapping, attempts: Sequence[Mapping], drivers: list[dict],
              supply: Mapping, now: datetime) -> Turn:
    try:
        return _next_turn(hold, reservation, window, attempts, drivers, supply, now)
    except (AttributeError, KeyError, TypeError, ValueError):
        return Turn("HOLD", "BASIS_INSUFFICIENT")


def _next_turn(hold, reservation, window, attempts, drivers, supply, now) -> Turn:
    scheduled_at, deadlines = hold["scheduled_at"], (hold["expires_at"], hold["quote_valid_until"], hold["bay_expires_at"])
    times = (now, scheduled_at, reservation["scheduled_at"], window["opens_at"], window["closes_at"], *deadlines,
             *(a["expires_at"] for a in attempts))
    opened = [a for a in attempts if a["closed_at"] is None]
    if (any(x.utcoffset() is None for x in times) or window["closes_at"] != reservation["scheduled_at"]
            or not all(type(x[name]) is int for x in (hold, reservation) for name in ("version", "dispatch_generation", "seat_count"))
            or not 1 <= hold["seat_count"] <= 4 or hold["taxi_type"] not in TAXI_TYPES
            or not _is_history(attempts)):
        return Turn("HOLD", "BASIS_INSUFFICIENT")
    if any(a["decision"] == "ACCEPTED" for a in attempts):
        return Turn("HANDOFF", "ACCEPTED")  # 정각 전에 받은 수락은 뒤의 만료가 덮지 않는다
    if reservation["status"] == "CONFIRMED":
        return Turn("HOLD", "TORN_RECORD")  # 수락 기록 없는 확정은 풀지 않는다
    if hold["status"] != "DRIVER_PENDING":
        return Turn("STOP", "PROPOSAL_NOT_PENDING")
    closes = opened[0]["attempt_no"] if opened else None
    if reservation["status"] not in WAITING:
        return Turn("RELEASE", "CANCELED" if reservation["status"] == "CANCELED" else "NOT_WAITING", closes=closes)
    if any(reservation[name] != hold[name] for name in SAME):
        return Turn("RELEASE", "RESERVATION_CHANGED", closes=closes)
    if now >= scheduled_at:
        return Turn("RELEASE", "WINDOW_CLOSED", closes=closes)
    if hold["bay_status"] != "HELD" or now >= hold["bay_expires_at"]:
        return Turn("RELEASE", "BAY_LOST", closes=closes)
    if now >= min(deadlines):
        return Turn("RELEASE", "HOLD_EXPIRED", closes=closes)
    if now < window["opens_at"]:
        return Turn("DEFER", "NOT_OPEN")
    cap = min(*deadlines, scheduled_at)
    if opened and now < opened[0]["expires_at"]:
        return Turn("KEEP", None, attempt_no=closes, respond_by=min(opened[0]["expires_at"], cap))
    if len(attempts) >= rules.MAX_ATTEMPTS:
        return Turn("RELEASE", "NO_DRIVER", closes=closes)
    need = {"proposal_id": hold["proposal_id"], "zone_id": hold["zone_id"], "pickup_at": scheduled_at,
            "seat_count": hold["seat_count"], "is_pool": False, "taxi_type": hold["taxi_type"]}
    ranked, reasons = rules.rank_drivers(need, drivers, supply, {a["driver_id"] for a in attempts}, now)
    if not ranked:
        if "ETA_UNKNOWN" in reasons.values():
            return Turn("DEFER", "ETA_UNKNOWN", closes=closes)
        return Turn("RELEASE", "NO_DRIVER", closes=closes)
    respond_by = rules.driver_until(now, cap)
    return Turn("ASK", None, ranked[0]["shift_id"], len(attempts) + 1, respond_by, closes)


def _is_history(attempts: Sequence[Mapping]) -> bool:
    """차례는 1부터 이어지고, 열렸거나 수락한 차례는 마지막뿐이며, 열린 차례에는 결정이 없다."""
    return ([a["attempt_no"] for a in attempts] == list(range(1, len(attempts) + 1))
            and all(a["decision"] in DECISIONS for a in attempts)
            and all(a["closed_at"] is not None and a["decision"] != "ACCEPTED" for a in attempts[:-1])
            and all(a["decision"] is None for a in attempts if a["closed_at"] is None))
