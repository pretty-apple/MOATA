"""혼잡 예측.

shortcut: 지금은 현재 대기 인원을 그대로 예측값으로 쓴다. 학습된 모델(S3)이 생기면 predict()만 바꾼다.
"""


def predict(waiting_now):
    return {"in_5m": waiting_now, "in_10m": waiting_now}
