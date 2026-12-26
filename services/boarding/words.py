from typing import Any

NEAR_METERS, FAR_METERS = 30, 500
HIDDEN = "연락처가 들어 있어 전하지 못했어요."
ASKED = {
    "ASK_TO_WAIT": ("승차 지점으로 가고 있어요. 조금만 기다려 주실 수 있나요?", "{who} 지금 오고 있대요.", "조금만 기다려 주실 수 있으세요?"),
    "FIND_VEHICLE": ("승차 지점에 도착했는데 차량이 보이지 않아요. 어디에 계신가요?", "{who} 차를 못 찾고 있어요.", "지금 어디에 계세요?"),
    "ROAD_BLOCKED": ("가는 길이 막혀서 돌아가고 있어요. 차량이 계신 곳을 알려 주세요.", "{who} 길이 막혀서 다른 길로 오고 있대요.", "지금 어디에 계세요?"),
}


def where(meters: float | None) -> str:
    if meters is None:
        return "승객 위치는 확인하지 못했어요."
    if round(meters) <= NEAR_METERS:
        return "승객은 승차장 근처예요."
    if meters > FAR_METERS:
        return f"승객은 승차장에서 {FAR_METERS}미터 넘게 떨어져 있어요."
    return f"승객은 승차장에서 약 {round(meters, -1):.0f}미터 떨어져 있어요."


def question(q: Any) -> str:
    if q.turn == 2 and q.follow_up_question:
        return q.follow_up_question
    who = "다른 승객이" if q.last_call_id and q.last_call_id != q.call_id else "승객이"
    usual, situation, request = ASKED[q.purpose]
    is_near = q.meters is not None and round(q.meters) <= NEAR_METERS
    if q.message != usual:
        situation, request = "{who} 전할 말이 있대요.", q.message
    elif q.purpose == "ASK_TO_WAIT" and is_near:
        situation = "{who} 거의 다 왔대요."
    far = ""
    if q.meters is not None and not is_near:
        far = f" 승차장에서 {FAR_METERS}미터 넘게 떨어져 있대요." if q.meters > FAR_METERS else f" 승차장에서 {round(q.meters, -1):.0f}미터쯤 떨어져 있대요."
    return f"기사님, {situation.format(who=who)}{far} {request}"


def told(summary: str | None) -> str:
    if not summary:
        return "답을 못 들었다고 승객에게 전했어요."
    if summary == HIDDEN:
        return "답에 연락처가 들어 있어서 전하지 못했어요."
    said = summary.removeprefix("기사님이 ").removesuffix(" 했어요.")
    if summary == f"기사님이 {said} 했어요." and said.endswith("고"):
        return f"네, {said} 전했어요."
    return f"승객에게 이렇게 전했어요. {summary}"
