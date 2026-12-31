"""차를 찾을 때 장소만 되풀이하는 답과 눈에 띄는 물건을 구분한다."""

import re

ASK_LANDMARK = "앞에 무엇이 보이나요?"
GENERAL = re.compile(
    r"저는|제가|지금|그냥|여기|바로|저기|택시|저|차가|동문|정문|승차장|승차대|승차지점|승강장|에서|에|앞|옆|근처|"
    r"기다리고|대기중|서|와|있어요|있습니다|있어|이에요|입니다|예요|이요|요|네|그쪽|그|주차해|도착했어요"
)


def needs_landmark(words: str) -> bool:
    text = re.sub(r"[\W_]", "", words)
    return bool(text and not GENERAL.sub("", text))


def landmark(words: str):
    # 동문에서 서북쪽 실내체육관을 향하는 시연용 방향(도). 실제 표지물은 현장 검증 전이다.
    text = "".join(words.split())
    for marker, degrees in (("주황색기둥", -72), ("주황기둥", -72), ("요금소", -84)):
        if marker in text:
            return {"name": "요금소" if marker == "요금소" else "주황색 기둥", "pan": degrees}
    return None
