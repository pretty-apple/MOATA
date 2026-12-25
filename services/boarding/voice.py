import os

from pydantic import BaseModel

from core.http import ApiError, text

FAKE = os.getenv("FAKE_AI_CALL") == "1"


class Unavailable(ApiError):
    def __init__(self):
        super().__init__(503, "VOICE_UNAVAILABLE", "음성을 알아듣지 못했습니다. 다시 말하거나 버튼으로 답해 주세요.")


class Answer(BaseModel):
    heard: str = ""
    is_clear: bool
    summary: text(100) | None = None
    is_wait_accepted: bool | None = None
    follow_up_question: text(60) | None = None


async def understand(audio: bytes, sample_rate: int, purpose: str, message: str, follow_up: str | None) -> Answer:
    if not FAKE:
        raise Unavailable()
    if len(audio) < sample_rate * 2 and not follow_up:
        return Answer(is_clear=False, follow_up_question="어디에 계신지 조금 더 자세히 말씀해 주시겠어요?")
    if purpose == "ASK_TO_WAIT":
        return Answer(is_clear=True, summary="기사님이 3분 기다리겠다고 했어요. (가짜 답변)", is_wait_accepted=True)
    return Answer(is_clear=True, summary="기사님이 3번 표지판 앞에 있다고 했어요. (가짜 답변)")
