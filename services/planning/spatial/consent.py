"""운행 전 약속한 승차 지점이 막혔을 때 승객의 답을 적용한다. 답하지 않은 승객을 옮기지 않는다.

운행이 확정된 뒤의 변경은 dispatch.pickup_reconsent가 맡는다.
"""
from collections.abc import Collection, Mapping

from planning.contract import PlanningError

DECISIONS = ("ACCEPT", "DECLINE", "EXPIRE")


def resolve(hold: Mapping, version: int, decision: str, open_candidates: Collection[str]) -> dict:
    """hold = {hold, version, state, alternative}. 답할 때 본 버전이 지금과 다르면 STALE이고, 그사이 막힌 대체 지점은 받지 않는다."""
    if decision not in DECISIONS:
        raise PlanningError("DECISION")
    if type(version) is not int or version != hold["version"] or hold["state"] != "RECONSENT_REQUIRED":
        raise PlanningError("STALE")
    if decision != "ACCEPT":
        return {**hold, "version": version + 1, "state": "PAUSED", "alternative": None}
    if not hold.get("alternative") or hold["alternative"] not in open_candidates:
        raise PlanningError("CLOSED")
    return {**hold, "version": version + 1, "hold": hold["alternative"], "state": "HELD", "alternative": None}
