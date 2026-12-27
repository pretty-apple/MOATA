"""매칭 작업의 등록 근거. A에 보내는 요청 본문과 따로 다니며, 등록할 때 요청과 지금 DB 값에 대조한다."""
import json
from dataclasses import dataclass, field
from typing import Self

from dispatch import repository as repo


def canonical(body) -> str | None:
    """내용이 같으면 같은 글. true와 1, 3과 3.0은 다르다. JSON으로 나타낼 수 없으면 None."""
    try:
        return json.dumps(body, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class JobBasis:
    """요청을 만들 때 같은 잠금 안에서 읽은 것. 글로 굳혀 두어 요청을 고쳐도 바뀌지 않고, 회원 ID와 좌표는 출력에 보이지 않는다."""
    job_id: str
    body: str = field(repr=False)
    calls: str = field(repr=False)

    @classmethod
    def of(cls, request: dict, calls: dict[str, dict]) -> Self:
        """calls는 request를 만들 때 읽은 그 값이어야 한다. 잃어버린 근거를 나중에 다시 읽은 값으로 만들면 안 된다."""
        read = {i: {"versions": [c["version"], c["route_version"], c["dispatch_generation"]], **was} for (i, was), c in
                zip(repo.basis_of(calls).items(), calls.values(), strict=True)}
        return cls(request["job_id"], canonical(request), canonical(read))

    def read(self, request: dict) -> dict[str, dict] | None:
        """이 요청의 근거면 {호출: {versions, members, dropoffs}}. 다른 요청의 것이거나 요청이 바뀌었거나 근거가 깨졌으면 None."""
        if self.body is None or self.job_id != request.get("job_id") or self.body != canonical(request):
            return None
        try:
            calls = json.loads(self.calls)
            is_whole = calls.keys() == {c["call_id"] for c in request["calls"]} and all(c.keys() == {"versions", "members", "dropoffs"} for c in calls.values())
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
        return calls if is_whole else None
