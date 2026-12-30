class DeclinedError(Exception):
    """결제사가 분명히 거절했다. 돈은 움직이지 않았다."""


class NoAnswerError(Exception):
    """응답이 없다. 돈이 움직였는지 모른다. 실패로 다루면 안 된다."""
