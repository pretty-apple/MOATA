"""배차 저장 단계의 규칙. 넘겨받은 시각과 값만 보고 DB·시계·네트워크를 쓰지 않는다."""
import json
import re
from datetime import datetime, timedelta

HOLD = timedelta(seconds=90)
REP_REPLY = timedelta(seconds=45)
DRIVER_REPLY = timedelta(seconds=15)
MAX_INT = 2**31 - 1  # 금액을 저장하는 DB int의 끝
LOCATION_AGE = timedelta(seconds=30)
MAX_ATTEMPTS = 3
TAXI_TYPE = "MEDIUM"
MAX_POOL_SEATS = 3  # 외부 동승은 두 일행을 합쳐 3명까지다
MAX_SOLO_SEATS = 4  # 차량 정원은 check_driver가 따로 본다


def hold_until(started_at: datetime, *limits: datetime) -> datetime:
    """임시 확보 마감. 호출 대기·정차 확보·견적·승차 시각 중 하나라도 이르면 그때 끝난다."""
    return min(started_at + HOLD, *limits)


def rep_until(started_at: datetime, hold: datetime) -> datetime:
    return min(started_at + REP_REPLY, hold)


def driver_until(requested_at: datetime, hold: datetime) -> datetime:
    return min(requested_at + DRIVER_REPLY, hold)


def _holds(body: object, wanted: dict) -> bool:
    """body에 wanted의 값이 형식까지 같게 들어 있는지. 파이썬은 True == 1이라 값만 비교하면 망가진 기록이 통과한다."""
    return isinstance(body, dict) and all(type(body.get(k)) is type(v) and body[k] == v for k, v in wanted.items())


def _is_time(value: object) -> bool:
    """서버가 응답에 적는 시각 표기(core.http.utc_z)이고 실제로 있는 시각인지. 조회할 때 고르는 SQL(matching.repository)도 같은 표기만 받는다."""
    try:
        return (isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3])(:[0-5][0-9]){2}Z", value) is not None
                and datetime.fromisoformat(value) is not None)
    except ValueError:
        return False


def is_receipt(receipt: object, proposal_id: str, call_id: str, version: int, rep_id: str, decision: str) -> bool:
    """대표가 처음 응답할 때 남긴 영수증이 이 제안·호출·version·대표·결정의 것이고, 돌려줄 응답 본문이 온전한지.

    본문의 상태는 응답한 그때의 것이다. 지금 상태와 비교하지 않고, 그 결정 직후에 나올 수 있는 조합인지만 본다.
    """
    if not _holds(receipt, {"version": version, "rep_id": rep_id, "decision": decision}):
        return False
    body = receipt.get("response")
    if (not _holds(body, {"proposal_id": proposal_id, "call_id": call_id, "version": version, "decision": decision})
            or body.keys() != {"proposal_id", "call_id", "version", "decision", "replied_at", "status", "is_all_accepted", "expires_at", "close_reason"}
            or not _is_time(body["replied_at"]) or not _is_time(body["expires_at"])):
        return False
    after = ([("CLOSED", False, "REP_REJECTED")] if decision == "DECLINED" else [("REP_PENDING", False, None), ("DRIVER_PENDING", True, None)])
    return any(_holds(body, dict(zip(("status", "is_all_accepted", "close_reason"), was, strict=True))) for was in after)


def check_quote(candidate: dict, parties: dict, quote: dict | None, now: datetime) -> str | None:
    """parties = {호출: {policy_id, participants, agreed_cap}}. 견적을 다시 받아야 하면 REQUOTE, 한 일행이라도 싸지 않으면 NOT_CHEAPER."""
    try:
        return _check_quote(candidate, parties, quote, now)
    except (KeyError, TypeError, ValueError):
        return "REQUOTE"


def _won(value) -> int:
    if type(value) is not int or not 0 <= value <= MAX_INT:
        raise ValueError("금액은 저장할 수 있는 0 이상의 정수")
    return value


def is_quote_form(quote, candidate: dict) -> bool:
    """저장하거나 비교하기 전에 보는 모양. 식별자·버전·금액의 자료형과 구간 수만 본다. 요금을 다시 계산하지 않는다."""
    try:
        body = json.dumps(quote, ensure_ascii=False, allow_nan=False).encode()  # 저장할 수 없는 값(NaN, 깨진 글자)이면 ValueError
        ids = [quote["quote_id"], *(i for f in quote["parties"] for i in (f["call_id"], f["policy_id"], *(s["participant_id"] for s in f["shares"])))]
        legs = quote["leg_fares_krw"]
        for won in (*legs, quote["estimated_income_krw"], *(f[k] for f in quote["parties"] for k in ("solo_estimate_krw", "pooled_estimate_krw", "offered_cap_krw")),
                    *(s["estimate_krw"] for f in quote["parties"] for s in f["shares"])):
            _won(won)
        return (b"\\u0000" not in body and all(isinstance(i, str) and i.strip() for i in ids) and type(quote["route_plan_version"]) is int
                and all(type(f["saving_krw"]) is int for f in quote["parties"])
                and isinstance(legs, list) and len(legs) == len(candidate["route_plan"]["legs"]))
    except (KeyError, TypeError, ValueError):
        return False


def _check_quote(candidate, parties, quote, now):
    if not is_quote_form(quote, candidate):
        return "REQUOTE"
    same = all(quote[k] == candidate[k] for k in ("candidate_id", "route_plan_id", "route_plan_version"))
    if not same or now >= datetime.fromisoformat(quote["valid_until"]):
        return "REQUOTE"
    if sorted(p["call_id"] for p in quote["parties"]) != sorted(parties):
        return "REQUOTE"
    is_cheaper = True
    for fare in quote["parties"]:
        party, shares = parties[fare["call_id"]], fare["shares"]
        solo, pooled, cap = (fare[k] for k in ("solo_estimate_krw", "pooled_estimate_krw", "offered_cap_krw"))
        agreed = party.get("agreed_cap")
        if (fare["policy_id"] != party["policy_id"] or fare["saving_krw"] != solo - pooled or pooled > cap
                or (agreed is not None and cap > agreed) or sum(s["estimate_krw"] for s in shares) != pooled
                or sorted(s["participant_id"] for s in shares) != sorted(party["participants"])):
            return "REQUOTE"
        is_cheaper = is_cheaper and pooled < solo
    return None if is_cheaper or len(parties) == 1 else "NOT_CHEAPER"


def fare_parties(calls: dict) -> dict:
    """견적을 대조할 때 쓰는 호출별 정책·동의 상한·참여자."""
    return {i: {"policy_id": c["policy_id"], "agreed_cap": c["agreed_cap"], "participants": [x["participant_id"] for x in c["people"]]} for i, c in calls.items()}


OFFER = ("solo_est", "pooled_est", "cap", "rep_id", "detour", "wait")


def offers_of(calls: dict, quote: dict, plan: dict, pickup_at: datetime) -> dict[str, tuple]:
    """일행마다 대표에게 보일 값. 순서는 OFFER와 같다."""
    detours = {x["participant_id"]: x["detour_seconds"] for x in plan["passenger_times"]}
    return {f["call_id"]: (f["solo_estimate_krw"], f["pooled_estimate_krw"], f["offered_cap_krw"], call["rep_id"],
                           max(detours[x["participant_id"]] for x in call["people"]), int((pickup_at - call["requested_at"]).total_seconds()))
            for f in quote["parties"] for call in [calls[f["call_id"]]]}


def check_group(calls: dict, seats: int) -> str | None:
    """함께 태울 자격과 조건. 확보할 때와 그 뒤 모든 단계에서 같은 기준을 쓴다."""
    if len(calls) == 1 and (call := next(iter(calls.values())))["mode"] == "SOLO":
        return _check_solo(call, seats)
    people, is_pool = [x for c in calls.values() for x in c["people"]], len(calls) == 2
    if any(not c["limits"] or len(c["people"]) != c["limits"]["headcount"] for c in calls.values()):
        return "PARTY_CHANGED"
    if not 1 <= len(calls) <= 2 or is_pool and seats > MAX_POOL_SEATS:
        return "PARTY_INELIGIBLE"
    if len(people) != seats or any(x["status"] != "ACTIVE" or not x["dropoff"] for x in people):
        return "PARTY_INELIGIBLE"
    if any(c["limits"]["taxi_type"] != TAXI_TYPE or (c["mode"] == "EXTERNAL_POOL") != is_pool for c in calls.values()):
        return "PARTY_INELIGIBLE"
    if is_pool and (any(c["limits"]["gender_rule"] != "SAME_GENDER" or (c["limits"]["max_size"] or 0) < seats for c in calls.values())
                    or len({x["gender"] for x in people}) != 1 or any(not x["phone_verified"] or not x["pool_consent_at"] for x in people)):
        return "PARTY_INELIGIBLE"
    return None


def _check_solo(call: dict, seats: int) -> str | None:
    """단독 호출은 대표 한 명과 하차지 한 곳만 저장한다. 좌석은 참여자 수가 아니라 저장한 인원이다."""
    limits, people = call["limits"], call["people"]
    if not limits or type(limits["headcount"]) is not int:
        return "PARTY_CHANGED"
    if type(seats) is not int or seats != limits["headcount"] or not 1 <= seats <= MAX_SOLO_SEATS or limits["taxi_type"] not in (TAXI_TYPE, "DELUXE"):
        return "PARTY_INELIGIBLE"
    if len(people) != 1 or people[0].get("role") != "REPRESENTATIVE" or people[0]["status"] != "ACTIVE" or not people[0]["dropoff"]:
        return "PARTY_INELIGIBLE"
    return None


def is_ready(calls: dict, as_of: str | None, now: datetime) -> bool:
    """탐색은 ready_at부터다. 외부 동승은 조합을 찾은 작업의 기준 시각(as_of)과, 기준 시각이 없는 단독·일행 전용은 지금과 비교한다."""
    until = datetime.fromisoformat(as_of) if as_of else now
    return all(c["limits"]["ready_at"] <= until for c in calls.values())


def check_limits(calls: dict, walks: dict[str, int], plan: dict, now: datetime) -> str | None:
    """정해진 지점과 경로가 지금 저장된 도보·우회 한도(분)를 지키고, 지금 출발해 걸어서 닿을 수 있는지. 한도와 딱 맞으면 받는다."""
    pickup_at = datetime.fromisoformat(plan["pickup_at"])
    detours = {x["participant_id"]: x["detour_seconds"] for x in plan["passenger_times"]}
    for call_id, call in calls.items():
        limits, walk = call["limits"], walks[call_id]
        if now + timedelta(seconds=walk) > pickup_at:
            return "PICKUP_UNREACHABLE"
        for limit, seconds in ((limits["walk_limit"], walk), (limits["detour_limit"], max(detours[x["participant_id"]] for x in call["people"]))):
            if limit is None and len(calls) == 2 or limit is not None and seconds > limit * 60:
                return "LIMIT_EXCEEDED"
    return None


def match_size(edges: dict[str, set[str]]) -> int:
    """조마다 서로 다른 차를 한 대씩 붙일 때 가능한 최대 조 수. 조가 많아도 재귀 한도에 걸리지 않게 반복문으로 찾는다."""
    taken: dict[str, str] = {}  # 근무 → 조
    held: dict[str, str] = {}  # 조 → 근무

    def place(group: str) -> bool:
        came: dict[str, str] = {}  # 근무 → 그 근무를 넘겨받을 조
        waiting = [group]
        for asking in waiting:  # 옮겨야 하는 조를 뒤에 붙여 가며 본다
            for shift in sorted(edges[asking]):
                if shift in came:
                    continue
                came[shift] = asking
                if shift in taken:
                    waiting.append(taken[shift])
                    continue
                while shift is not None:  # 빈 차를 찾았으니 온 길을 되짚어 한 대씩 넘긴다
                    owner = came[shift]
                    taken[shift] = owner
                    held[owner], shift = shift, held.get(owner)
                return True
        return False
    return sum(place(group) for group in sorted(edges))


def can_cover(edges: dict[str, set[str]]) -> bool:
    return match_size(edges) == len(edges)


def can_spare(edges: dict[str, set[str]], unknown: dict[str, set[str]], shift: str) -> bool:
    """이 차를 써도 다른 조가 탈 차가 줄지 않는지. unknown은 도착 시각을 몰라 아직 태울 수 있는지 모르는 차다.

    이 차와 이어진 조만 본다. 그 조들이 확인된 다른 차로 모두 탈 수 있으면 모르는 차가 있어도 된다.
    그렇지 않은데 모르는 차가 있으면, 나중에 이 차가 꼭 필요했던 것으로 밝혀질 수 있어 쓰지 않는다.
    """
    near, cars = set(), {shift}
    while more := {i for i in edges if i not in near and (edges[i] | unknown[i]) & cars}:
        near |= more
        cars |= {s for i in more for s in edges[i] | unknown[i]}
    rest = {i: edges[i] - {shift} for i in near}
    return can_cover(rest) or not any(unknown[i] for i in near) and match_size(rest) == match_size({i: edges[i] for i in near})


def rank_drivers(need: dict, drivers: list[dict], supply: dict, tried: set[str], now: datetime) -> tuple[list[dict], dict[str, str]]:
    """요청할 순서대로 정렬한 기사와, 제외한 근무별 사유. need = {proposal_id, zone_id, pickup_at, seat_count, is_pool}

    taxi_type 키가 없으면 중형이다. 값이 있으면 지원하는 차종이어야 하고 외부 동승은 중형만 된다.
    """
    found, reasons = [], {}
    for driver in drivers:
        reason = "ALREADY_ASKED" if driver["driver_id"] in tried else check_driver(need, driver, now)
        if not reason:
            reason, rank = _arrival(need, driver, supply, now)
        if reason:
            reasons[driver["shift_id"]] = reason
        else:
            found.append((*rank, driver["vehicle_id"], driver["shift_id"], driver))
    return [row[-1] for row in sorted(found, key=lambda row: row[:-1])], reasons


def eta_of(need: dict, driver: dict, supply: dict, now: datetime) -> datetime:
    """rank_drivers를 통과한 기사의 예상 도착 시각. 지점에서 기다리는 차는 이미 와 있다."""
    _, (tier, at) = _arrival(need, driver, supply, now)
    return now if tier == 1 else at


def confirm_by_of(need: dict, driver: dict, supply: dict, now: datetime) -> datetime:
    """rank_drivers를 통과한 기사를 늦어도 이때까지 확정해야 승차 시각에 닿는다. 딱 그 시각까지는 된다.

    지점에 있거나 이미 오는 중인 차는 확정이 늦어져도 도착이 늦어지지 않는다.
    """
    _, (tier, _) = _arrival(need, driver, supply, now)
    if tier != 3:
        return need["pickup_at"]
    row = supply["etas"][driver["shift_id"], need["zone_id"]]
    return row["computed_at"] + (need["pickup_at"] - row["eta"])


def check_driver(need: dict, driver: dict, now: datetime) -> str | None:
    if driver["approval_status"] != "APPROVED" or driver["driver_status"] != "ACTIVE" or (need["is_pool"] and not driver["is_pool_dispatch_enabled"]):
        return "DRIVER_INELIGIBLE"
    if driver["duty_status"] == "OFFLINE":
        return "SHIFT_CLOSED"
    if driver["duty_status"] != "ONLINE" or driver["has_trip"] or driver["asked_by"] not in (None, need["proposal_id"]):
        return "DRIVER_BUSY"
    kind = need.get("taxi_type", TAXI_TYPE)  # None이나 모르는 차종을 중형으로 바꾸지 않는다
    if (driver["vehicle_status"] != "ACTIVE" or driver["taxi_type"] != kind or kind not in (TAXI_TYPE, "LARGE", "DELUXE")
            or (need["is_pool"] and kind != TAXI_TYPE) or not driver["is_same_driver"]
            or not driver["is_same_vehicle"] or driver["valid_from"] > now
            or (driver["valid_to"] and driver["valid_to"] <= now)):
        return "VEHICLE_INELIGIBLE"
    if min(driver["capacity"], driver["vehicle_capacity"]) < need["seat_count"]:
        return "INSUFFICIENT_SEATS"
    if not driver["recorded_at"] or not timedelta(0) <= now - driver["recorded_at"] <= LOCATION_AGE:
        return "LOCATION_STALE"
    return None


def _arrival(need: dict, driver: dict, supply: dict, now: datetime) -> tuple[str | None, tuple | None]:
    """지점 대기 차는 먼저 온 순서, 그다음 오는 중인 차와 주변 차는 도착이 빠른 순서."""
    is_here = driver["zone_id"] == need["zone_id"]
    if is_here and driver["phase"] == "WAITING":
        return (None, (1, driver["arrived_at"])) if now <= need["pickup_at"] else ("ETA_LATE", None)
    row = supply["etas"].get((driver["shift_id"], need["zone_id"]))
    if not row or (row["recorded_at"], row["seq"]) != (driver["recorded_at"], driver["seq"]) or row["status"] not in ("OK", "NO_ROUTE"):
        return "ETA_UNKNOWN", None  # 다른 위치로 계산했거나 아직 답이 없다. 없는 경로와 구분한다
    if row["status"] == "NO_ROUTE":
        return "NO_ROUTE", None
    is_inbound = is_here and driver["phase"] == "INBOUND"
    # 출발하지 않은 차는 계산한 뒤 흐른 시간만큼 늦게 도착한다
    delay = timedelta(0) if is_inbound else max(now - row["computed_at"], timedelta(0))
    if row["eta"] > need["pickup_at"] - delay:  # 아주 먼 시각에 더하면 날짜 범위를 넘으므로 먼저 비교한다
        return "ETA_LATE", None
    return None, (2 if is_inbound else 3, row["eta"] + delay)
