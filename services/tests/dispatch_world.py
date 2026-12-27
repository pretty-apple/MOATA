"""배차 시험이 함께 쓰는 A↔B 예시 J17. ID는 예시(C-1042, P2, B-3, V1)를 그대로 쓴다."""
import json
from pathlib import Path

J17 = json.loads((Path(__file__).parent / "data/dispatch_j17.json").read_text(encoding="utf-8"))
