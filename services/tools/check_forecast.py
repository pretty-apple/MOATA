"""B가 준 예제로 예측하고 검산한다: docker compose exec api python
tools/check_forecast.py
"""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from prediction.__main__ import main  # noqa: E402

KIT = Path(__file__).parents[1] / "tests/forecast_kit"
given, out = str(KIT / "inputs/b_to_e.json"), Path(tempfile.mkdtemp()) / "result.json"
failed = main(
    [
        "predict",
        "--input",
        given,
        "--as-of",
        "2026-12-24T13:00:00Z",
        "--history",
        str(KIT / "inputs/zone_minutes.csv"),
        "--passages",
        str(KIT / "inputs/entrance_passages.csv"),
        "--output",
        str(out),
    ]
) or main(["check", "--input", given, "--result", str(out)])
if failed:
    sys.exit(failed)
rows, expected = (
    json.loads(path.read_text(encoding="utf-8"))
    for path in (out, KIT / "expected/result.json")
)
for row in rows:
    for f in row["forecasts"]:
        print(
            f"{row['zone_id']}구역 {f['horizon_min']:>2}분 뒤  신규"
            f" {f['new_request_people']}명  미탑승 {f['waiting_people']}명  통과"
            f" {f['entrances'][0]['travel_seconds']}초"
        )
sys.exit(None if rows == expected else "B의 예상 결과와 다릅니다")
