"""신청 전 중형 일행의 초대·응답(P05)과 일행 경로 계획(P06).

이미 있는 일행을 받아 메모리에서만 다룬다. 일행 만들기, 내보내기, 나가기, 초대 상세, 요금, DB 저장은 없다.
actor_id는 서버가 로그인 토큰으로 확인한 사람이다. 요청 본문에서 받은 값을 넣지 않는다.

shortcut: 잠금과 영수증이 이 프로세스 안에만 있다. 서버를 여러 대 띄우기 전에 DB 잠금과 core/idempotency.py로 바꾼다.
"""
import hashlib
import json
from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any, Protocol
from uuid import uuid4

from core.http import ApiError, utc_z
from party import routes

MAX_PEOPLE, MAX_LIMIT_MINUTES = 3, 120
MEDIUM = "MEDIUM"
DRAFT = "DRAFT"  # 신청 전. 다른 값이면 모두 신청한 뒤로 본다
PENDING, ACCEPTED, DECLINED = "PENDING", "ACCEPTED", "DECLINED"
EXPIRED = "EXPIRED"  # 저장하지 않는다. 답이 없는 초대를 볼 때 시각으로 정한다
RECHECKS = ("HEADCOUNT", "CONSENT", "ROUTE")  # 구성원이 바뀌면 다시 확인할 것. 경로를 새로 만들 때 모두 확인한다


@dataclass(frozen=True)
class Dropoff:
    stop_id: str  # 같은 장소면 늘 같은 ID. 이 값이 같은 사람들은 한 번에 내린다
    name: str
    address: str
    lat: float
    lng: float


@dataclass(frozen=True)
class Acceptance:
    dropoff: Dropoff
    method_id: str
    is_pool_agreed: bool = False
    is_mixed_agreed: bool = False


@dataclass(frozen=True)
class Member:
    member_id: str
    dropoff: Dropoff | None = None
    detour_limit_seconds: int | None = None
    is_pool_agreed: bool = False
    is_mixed_agreed: bool = False


@dataclass(frozen=True)
class Invitation:
    invitation_id: str
    invitee_id: str
    expires_at: datetime
    status: str = PENDING


@dataclass(frozen=True)
class RoutePlan:
    route_plan_id: str
    version: int
    group_version: int
    detour_limit_minutes: int
    order: tuple[str, ...]
    recommended: tuple[str, ...]


@dataclass(frozen=True)
class Party:
    group_id: str
    representative_id: str
    origin_id: str
    members: tuple[Member, ...]  # 수락한 사람만. 대표도 들어 있다
    taxi_type: str = MEDIUM
    status: str = DRAFT
    version: int = 1
    capacity: int = MAX_PEOPLE
    is_external_pool: bool = False
    is_mixed: bool = False
    invitations: tuple[Invitation, ...] = ()
    plan: RoutePlan | None = None
    plan_version: int = 0  # 마지막으로 쓴 계획 버전. 계획을 새로 만들어도 1로 돌아가지 않는다
    is_confirmed: bool = False
    rechecks: tuple[str, ...] = RECHECKS


class Checks(Protocol):
    """서버가 직접 확인하는 것. True가 아닌 답은 모두 거절이다. 잠금 밖에서 부른다."""

    def may_invite(self, representative_id: str, invitee_id: str) -> bool: ...
    def is_phone_verified(self, member_id: str) -> bool: ...
    def has_required_consents(self, member_id: str) -> bool: ...
    def is_own_dropoff(self, member_id: str, dropoff: Dropoff) -> bool: ...
    def is_payment_ready(self, member_id: str, method_id: str) -> bool: ...


class DenyAll:
    """기본값. 인증과 결제가 실제로 연결되기 전에는 아무도 초대하거나 수락하지 못한다."""

    def may_invite(self, representative_id: str, invitee_id: str) -> bool:
        return False

    def is_phone_verified(self, member_id: str) -> bool:
        return False

    def has_required_consents(self, member_id: str) -> bool:
        return False

    def is_own_dropoff(self, member_id: str, dropoff: Dropoff) -> bool:
        return False

    def is_payment_ready(self, member_id: str, method_id: str) -> bool:
        return False


@dataclass(frozen=True)
class Attempt:
    """멱등 키 하나로 하려는 일. 내용은 주소와 결제수단이 들어 있어 해시만 남긴다."""
    actor_id: str
    key: str
    digest: str


Work = Callable[[Party], tuple[Party, dict]]  # 검사하고 새 스냅샷과 답을 만든다. 저장은 하지 않는다


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _invalid() -> ApiError:
    return ApiError(400, "INVALID_REQUEST", "유효하지 않은 요청입니다.")


def _group_not_found() -> ApiError:
    return ApiError(404, "GROUP_NOT_FOUND", "일행을 찾을 수 없습니다.")


def _invitation_not_found() -> ApiError:
    return ApiError(404, "INVITATION_NOT_FOUND", "초대를 찾을 수 없습니다.")


def _plan_not_found() -> ApiError:
    return ApiError(404, "ROUTE_PLAN_NOT_FOUND", "경로가 바뀌었거나 없습니다. 경로를 다시 만들어 주세요.")


def _version_conflict() -> ApiError:
    return ApiError(409, "VERSION_CONFLICT", "내용이 바뀌었습니다. 최신 내용을 확인해 주세요.")


def _already_member() -> ApiError:
    return ApiError(409, "ALREADY_MEMBER", "이미 일행입니다.")


def _full() -> ApiError:
    return ApiError(409, "GROUP_FULL", "일행 정원이 찼습니다.")


ROUTE_ERRORS = {
    routes.COST_MISSING: (503, "ROUTE_COST_UNAVAILABLE", "지금은 경로 시간을 확인할 수 없습니다. 잠시 후 다시 시도해 주세요."),
    routes.COST_INVALID: (503, "ROUTE_COST_UNAVAILABLE", "지금은 경로 시간을 확인할 수 없습니다. 잠시 후 다시 시도해 주세요."),
    routes.ORDER_INVALID: (400, "INVALID_REQUEST", "유효하지 않은 요청입니다."),
    routes.DETOUR_LIMIT: (409, "ROUTE_NOT_FEASIBLE", "우회 한도를 지킬 수 없는 순서입니다."),
    routes.NOT_FEASIBLE: (409, "ROUTE_NOT_FEASIBLE", "우회 한도를 지키는 경로가 없습니다."),
    routes.NOT_EDITABLE: (409, "ROUTE_NOT_EDITABLE", "순서를 바꿀 수 없는 경로입니다."),
    routes.RIDERS_INVALID: (409, "ROUTE_NOT_FEASIBLE", "이 일행으로는 경로를 만들 수 없습니다."),
}


def _route(calculate: Callable[..., routes.Route], *args: Any) -> routes.Route:
    try:
        return calculate(*args)
    except routes.RouteError as error:
        raise ApiError(*ROUTE_ERRORS[error.code]) from error


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) and len(value) <= 200


def _is_degree(value: Any, limit: int) -> bool:
    # NaN과 무한대도 이 비교에서 거짓이다. float로 바꾸는 검사는 아주 큰 정수에서 OverflowError를 낸다
    return type(value) in (int, float) and abs(value) <= limit


def _is_count(value: Any, low: int, high: int | None = None) -> bool:
    return type(value) is int and value >= low and (high is None or value <= high)


def _is_dropoff(value: Any) -> bool:
    return (isinstance(value, Dropoff) and _is_text(value.stop_id) and _is_text(value.name) and _is_text(value.address)
            and _is_degree(value.lat, 90) and _is_degree(value.lng, 180))


def _is_acceptance(value: Any) -> bool:
    return (isinstance(value, Acceptance) and _is_dropoff(value.dropoff) and _is_text(value.method_id)
            and type(value.is_pool_agreed) is bool and type(value.is_mixed_agreed) is bool)


def _attempt(actor_id: str, key: str, operation: str, *inputs: Any) -> Attempt:
    if not _is_text(actor_id) or not _is_text(key):
        raise _invalid()
    return Attempt(actor_id, key, hashlib.sha256(json.dumps([operation, *inputs]).encode()).hexdigest())


def _is_tuple_of(values: Any, kind: type) -> bool:
    return type(values) is tuple and all(isinstance(value, kind) for value in values)


def _is_invitation(value: Invitation, member_ids: list[str]) -> bool:
    return (_is_text(value.invitation_id) and _is_text(value.invitee_id) and isinstance(value.expires_at, datetime)
            and value.expires_at.tzinfo is not None and value.status in (PENDING, ACCEPTED, DECLINED)
            and (value.status != ACCEPTED or value.invitee_id in member_ids))


def _check_party(party: Party) -> None:
    # 리스트를 받으면 밖에서 고쳐 잠금과 버전을 건너뛸 수 있다
    if not _is_tuple_of(party.members, Member) or not _is_tuple_of(party.invitations, Invitation):
        raise ValueError("구성원과 초대는 바꿀 수 없는 tuple이어야 한다")
    ids = [m.member_id for m in party.members]
    is_valid = (
        all(map(_is_text, (party.group_id, party.origin_id, *ids))) and party.representative_id in ids and len(set(ids)) == len(ids)
        and _is_count(party.capacity, 1, MAX_PEOPLE) and len(ids) <= party.capacity and _is_count(party.version, 1)
        and all(m.dropoff is None or _is_dropoff(m.dropoff) for m in party.members)
        and all(m.dropoff is None or _is_consistent_stop(party, m.dropoff) for m in party.members)
        and all(_is_invitation(i, ids) for i in party.invitations) and party.plan is None)
    if not is_valid:
        raise ValueError("올바르지 않은 일행이다")


def _member(party: Party, actor_id: str) -> Member | None:
    return next((m for m in party.members if m.member_id == actor_id), None)


def _require_representative(party: Party, actor_id: str) -> None:
    if party.representative_id != actor_id:
        raise ApiError(403, "NOT_REPRESENTATIVE", "일행의 대표만 할 수 있습니다.")


def _require_open(party: Party) -> None:
    if party.status != DRAFT:
        raise ApiError(409, "GROUP_ALREADY_REQUESTED", "이미 신청한 일행은 바꿀 수 없습니다.")
    if party.taxi_type != MEDIUM:
        raise ApiError(409, "NOT_MEDIUM", "중형 택시 일행만 할 수 있습니다.")


def _require_personal_consents(party: Party, person: Member | Acceptance) -> None:
    if party.is_external_pool and person.is_pool_agreed is not True:
        raise ApiError(409, "POOL_CONSENT_REQUIRED", "다른 일행과 함께 타는 데 본인이 동의해야 합니다.")
    if party.is_external_pool and party.is_mixed and person.is_mixed_agreed is not True:
        raise ApiError(409, "MIXED_CONSENT_REQUIRED", "일행 모두 혼성 동승에 동의해야 합니다.")


def _is_consistent_stop(party: Party, dropoff: Dropoff) -> bool:
    """같은 ID가 다른 곳을 가리키면 한 번에 내려 줄 수 없다."""
    same = [m.dropoff for m in party.members if m.dropoff and m.dropoff.stop_id == dropoff.stop_id]
    return dropoff.stop_id != party.origin_id and all((d.lat, d.lng) == (dropoff.lat, dropoff.lng) for d in same)


def _require_consistent_stop(party: Party, dropoff: Dropoff) -> None:
    if not _is_consistent_stop(party, dropoff):
        raise ApiError(409, "DROPOFF_CONFLICT", "하차지를 다시 선택해 주세요.")


def _status_at(invitation: Invitation, now: datetime) -> str:
    # utc_z는 초 아래를 버린다. 화면에 보인 그 시각부터 만료되도록 여기서도 UTC로 바꿔 버린다
    expires_at = invitation.expires_at.astimezone(timezone.utc).replace(microsecond=0)
    return EXPIRED if invitation.status == PENDING and now >= expires_at else invitation.status


def _join(party: Party, invitation: Invitation, acceptance: Acceptance) -> Party:
    if _member(party, invitation.invitee_id):
        raise _already_member()
    if len(party.members) >= party.capacity:
        raise _full()
    _require_personal_consents(party, acceptance)
    _require_consistent_stop(party, acceptance.dropoff)
    member = Member(invitation.invitee_id, acceptance.dropoff, None, acceptance.is_pool_agreed, acceptance.is_mixed_agreed)
    return replace(_answered(party, invitation, ACCEPTED), members=(*party.members, member), version=party.version + 1,
                   plan=None, is_confirmed=False, rechecks=RECHECKS)


def _answered(party: Party, invitation: Invitation, status: str) -> Party:
    return replace(party, invitations=tuple(replace(i, status=status) if i == invitation else i for i in party.invitations))


def _riders(party: Party) -> list[routes.Rider]:
    if any(m.dropoff is None for m in party.members):
        raise ApiError(409, "DROPOFF_REQUIRED", "일행 모두 하차지를 정해야 합니다.")
    return [routes.Rider(m.member_id, party.group_id, m.dropoff.stop_id, m.detour_limit_seconds) for m in party.members]


def _refs(plan: RoutePlan) -> dict[str, str]:
    """정차 ID는 장소를 알아낼 수 있는 값이라 앱에는 이 계획 안에서만 쓰는 이름을 준다. 순서를 바꿔도 이름은 그대로다."""
    return {stop_id: f"S{i}" for i, stop_id in enumerate(sorted(plan.order), 1)}


class PartyService:
    def __init__(self, parties: Iterable[Party], *, invite_ttl: timedelta, checks: Checks | None = None, costs: routes.Costs | None = None,
                 now: Callable[[], datetime] = _utc_now) -> None:
        parties = tuple(parties)
        for party in parties:
            _check_party(party)
        self._parties = {party.group_id: party for party in parties}
        if len(self._parties) != len(parties) or invite_ttl < timedelta(seconds=1):  # 초 아래를 버리므로 더 짧으면 만들자마자 만료된다
            raise ValueError("일행이 겹치거나 초대 유효 시간이 1초보다 짧다")
        invitation_ids = [i.invitation_id for party in parties for i in party.invitations]
        if len(set(invitation_ids)) != len(invitation_ids):  # 응답은 초대 ID만으로 일행을 찾는다
            raise ValueError("초대 ID가 겹친다")
        self._locks = {group_id: Lock() for group_id in self._parties}
        self._receipts: dict[tuple[str, str], tuple[str, dict]] = {}
        self._receipt_lock = Lock()  # 같은 키를 두 일행에 동시에 써도 하나만 저장한다. 늘 일행 잠금 다음에 잡는다
        self._invite_ttl, self._now = invite_ttl, now
        self._checks: Checks = checks or DenyAll()
        self._costs = routes.freeze_costs(costs or {})

    def snapshot(self, group_id: str) -> Party:
        """서버 안에서만 쓴다. 모두의 하차지가 들어 있어 앱에 그대로 보내지 않는다."""
        if group_id not in self._locks:
            raise _group_not_found()
        with self._locks[group_id]:
            return self._parties[group_id]

    def members(self, actor_id: str, group_id: str) -> dict:
        """수락하지 않은 초대는 대표에게만 보인다. accepted_count에는 넣지 않는다."""
        party = self.snapshot(group_id)
        if not _member(party, actor_id):
            raise ApiError(403, "NOT_GROUP_MEMBER", "이 일행만 볼 수 있습니다.")
        is_representative = actor_id == party.representative_id
        shown = [{"member_no": i, "is_me": m.member_id == actor_id, "is_representative": m.member_id == party.representative_id,
                  "status": ACCEPTED} for i, m in enumerate(party.members, 1)]
        if is_representative:
            now = self._now()
            latest = {i.invitee_id: i for i in party.invitations if not _member(party, i.invitee_id)}  # 다시 초대했으면 마지막 것만
            shown += [{"member_no": no, "is_me": False, "is_representative": False, "status": _status_at(i, now),
                       "invitation_id": i.invitation_id, "expires_at": utc_z(i.expires_at)}
                      for no, i in enumerate(latest.values(), len(shown) + 1)]
        return {"group_id": group_id, "version": party.version, "status": party.status, "accepted_count": len(party.members),
                "capacity": party.capacity, "is_representative": is_representative, "members": shown}

    def invite(self, actor_id: str, group_id: str, invitee_id: str, key: str) -> dict:
        if not _is_text(invitee_id):
            raise _invalid()

        def work(party: Party) -> tuple[Party, dict]:
            _require_representative(party, actor_id)
            _require_open(party)
            if invitee_id == actor_id:
                raise ApiError(400, "CANNOT_INVITE_SELF", "본인은 초대할 수 없습니다.")
            if _member(party, invitee_id):
                raise _already_member()
            now = self._now()
            if any(i.invitee_id == invitee_id and _status_at(i, now) == PENDING for i in party.invitations):
                raise ApiError(409, "INVITATION_EXISTS", "이미 초대한 사람입니다.")
            if len(party.members) >= party.capacity:  # 답을 기다리는 초대는 자리를 차지하지 않는다
                raise _full()
            made = Invitation(str(uuid4()), invitee_id, now + self._invite_ttl)
            return replace(party, invitations=(*party.invitations, made)), {
                "invitation_id": made.invitation_id, "group_id": group_id, "status": PENDING, "expires_at": utc_z(made.expires_at)}

        def verify(_: Party) -> None:
            if self._checks.may_invite(actor_id, invitee_id) is not True:
                raise ApiError(409, "INVITEE_NOT_VERIFIED", "초대할 수 있는 사람인지 확인하지 못했습니다.")

        return self._run(_attempt(actor_id, key, "INVITE", group_id, invitee_id), lambda p: p.group_id == group_id, _group_not_found, work, verify)

    def respond(self, actor_id: str, invitation_id: str, decision: str, key: str, acceptance: Acceptance | None = None,
                version: int | None = None) -> dict:
        """version은 화면이 본 일행 버전이다. 주면 그사이 일행이 바뀌었을 때 막는다."""
        if decision not in (ACCEPTED, DECLINED) or not (version is None or _is_count(version, 1)):
            raise _invalid()
        if decision == ACCEPTED and not _is_acceptance(acceptance):
            raise _invalid()
        details = acceptance if decision == ACCEPTED else None  # 거절에는 하차지와 결제수단을 쓰지도 남기지도 않는다

        def work(party: Party) -> tuple[Party, dict]:
            invitation = next((i for i in party.invitations if i.invitation_id == invitation_id), None)
            if not invitation or invitation.invitee_id != actor_id:
                raise _invitation_not_found()
            if invitation.status != PENDING:
                raise ApiError(409, "INVITATION_ALREADY_RESPONDED", "이미 응답한 초대입니다.")
            if _status_at(invitation, self._now()) == EXPIRED:
                raise ApiError(409, "INVITATION_EXPIRED", "초대의 유효 시간이 지났습니다.")
            _require_open(party)
            if version is not None and version != party.version:
                raise _version_conflict()
            result = {"invitation_id": invitation_id, "status": decision}
            if not details:
                return _answered(party, invitation, DECLINED), result
            joined = _join(party, invitation, details)
            return joined, {**result, "group_id": party.group_id, "group_version": joined.version, "accepted_count": len(joined.members)}

        def verify(_: Party) -> None:
            self._require_verified(actor_id)
            if self._checks.is_own_dropoff(actor_id, details.dropoff) is not True:
                raise ApiError(409, "DROPOFF_NOT_VERIFIED", "본인의 하차지를 확인하지 못했습니다.")
            if self._checks.is_payment_ready(actor_id, details.method_id) is not True:
                raise ApiError(409, "PAYMENT_NOT_READY", "결제수단을 확인하지 못했습니다.")

        attempt = _attempt(actor_id, key, "RESPOND", invitation_id, decision, version, details and asdict(details))
        return self._run(attempt, lambda p: any(i.invitation_id == invitation_id for i in p.invitations), _invitation_not_found, work,
                         verify if details else None)

    def create_route_plan(self, actor_id: str, group_id: str, taxi_type: str, detour_limit_minutes: int, key: str) -> dict:
        """추천 순서로 새 계획을 만든다. 앞의 계획은 ID도 버전도 더는 쓸 수 없다."""
        if not _is_count(detour_limit_minutes, 0, MAX_LIMIT_MINUTES):
            raise _invalid()
        if taxi_type != MEDIUM:
            raise ApiError(409, "NOT_MEDIUM", "중형 택시 일행만 할 수 있습니다.")
        verified_version: int | None = None

        def work(party: Party) -> tuple[Party, dict]:
            _require_representative(party, actor_id)
            _require_open(party)
            if verified_version not in (None, party.version):  # 확인하는 사이 들어온 사람은 확인하지 않았다
                raise _version_conflict()
            if len(party.members) > party.capacity:
                raise _full()
            for member in party.members:
                _require_personal_consents(party, member)
            route = _route(routes.recommend, party.origin_id, _riders(party), self._costs, detour_limit_minutes * 60)
            plan = RoutePlan(str(uuid4()), party.plan_version + 1, party.version, detour_limit_minutes, route.order, route.order)
            planned = replace(party, plan=plan, plan_version=plan.version, is_confirmed=False, rechecks=())
            return planned, self._plan_view(planned, plan, actor_id)

        def verify(party: Party) -> None:
            nonlocal verified_version
            self._require_everyone_verified(party)
            verified_version = party.version

        attempt = _attempt(actor_id, key, "CREATE_PLAN", group_id, taxi_type, detour_limit_minutes)
        return self._run(attempt, lambda p: p.group_id == group_id, _group_not_found, work, verify)

    def read_route_plan(self, actor_id: str, route_plan_id: str) -> dict:
        party = self.snapshot(self._find(lambda p: p.plan is not None and p.plan.route_plan_id == route_plan_id, _plan_not_found))
        return self._plan_view(party, self._current_plan(party, route_plan_id, actor_id), actor_id)

    def edit_stops(self, actor_id: str, route_plan_id: str, version: int, stop_order: list[str], key: str) -> dict:
        """전체 순서를 바꾼다. 추천으로 되돌릴 때는 recommended_order를 그대로 보낸다. 지금과 같은 순서면 아무것도 바꾸지 않는다.

        계획을 만든 뒤 동의를 거둔 사람이 있을 수 있어 만들 때처럼 모두 다시 확인한다.
        """
        if not _is_count(version, 1) or not isinstance(stop_order, list):
            raise _invalid()
        asked = tuple(stop_order)  # 확인하는 사이 밖에서 리스트를 고쳐도 검사, 해시, 저장이 모두 같은 순서를 쓴다
        if not all(_is_text(ref) for ref in asked):
            raise _invalid()

        def work(party: Party) -> tuple[Party, dict]:
            plan = self._current_plan(party, route_plan_id, actor_id)
            _require_representative(party, actor_id)
            _require_open(party)
            for member in party.members:
                _require_personal_consents(party, member)
            if party.is_external_pool:  # 다른 일행의 하차 순서까지 바뀐다
                raise ApiError(*ROUTE_ERRORS[routes.NOT_EDITABLE])
            if plan.version != version:
                raise _version_conflict()
            stop_ids = {ref: stop_id for stop_id, ref in _refs(plan).items()}
            order = [stop_ids.get(ref, "") for ref in asked]
            route = _route(routes.reorder, party.origin_id, _riders(party), self._costs, plan.detour_limit_minutes * 60, order)
            if route.order == plan.order:
                return party, self._plan_view(party, plan, actor_id)
            plan = replace(plan, version=plan.version + 1, order=route.order)
            edited = replace(party, plan=plan, plan_version=plan.version, is_confirmed=False)
            return edited, self._plan_view(edited, plan, actor_id)

        attempt = _attempt(actor_id, key, "EDIT_STOPS", route_plan_id, version, asked)
        # 확인하는 사이 일행이나 계획이 바뀌면 잠근 뒤의 work가 계획 ID와 버전으로 막는다
        return self._run(attempt, lambda p: p.plan is not None and p.plan.route_plan_id == route_plan_id, _plan_not_found, work,
                         self._require_everyone_verified)

    def _run(self, attempt: Attempt, holds: Callable[[Party], bool], missing: Callable[[], ApiError], work: Work,
             verify: Callable[[Party], None] | None = None) -> dict:
        """work가 오류를 내면 일행도 키도 그대로다. verify는 오래 걸릴 수 있어 잠금 밖에서 부르고, 그 뒤 잠근 채 처음부터 다시 검사한다."""
        if done := self._replay(attempt):  # 그사이 사라진 계획이어도 처음 답을 준다
            return done
        group_id = self._find(holds, missing)
        if verify:
            with self._locks[group_id]:
                if done := self._replay(attempt):
                    return done
                seen = self._parties[group_id]
                work(seen)
            verify(seen)
        with self._locks[group_id]:
            if done := self._replay(attempt):
                return done
            party, result = work(self._parties[group_id])
            with self._receipt_lock:
                if done := self._replay(attempt):
                    return done
                self._receipts[attempt.actor_id, attempt.key] = attempt.digest, deepcopy(result)
                self._parties[group_id] = party
            return result

    def _replay(self, attempt: Attempt) -> dict | None:
        digest, result = self._receipts.get((attempt.actor_id, attempt.key), (attempt.digest, None))
        if digest != attempt.digest:
            raise ApiError(409, "IDEMPOTENCY_KEY_REUSED", "같은 키로 다른 내용을 요청했습니다.")
        return deepcopy(result)

    def _find(self, holds: Callable[[Party], bool], missing: Callable[[], ApiError]) -> str:
        for party in tuple(self._parties.values()):
            if holds(party):
                return party.group_id
        raise missing()

    def _require_verified(self, member_id: str) -> None:
        if self._checks.is_phone_verified(member_id) is not True:
            raise ApiError(403, "PHONE_NOT_VERIFIED", "휴대폰 인증이 필요합니다.")
        if self._checks.has_required_consents(member_id) is not True:
            raise ApiError(403, "REQUIRED_CONSENT_MISSING", "필수 약관 동의가 필요합니다.")

    def _require_everyone_verified(self, party: Party) -> None:
        for member in party.members:
            self._require_verified(member.member_id)

    def _current_plan(self, party: Party, route_plan_id: str, actor_id: str) -> RoutePlan:
        plan = party.plan
        if not plan or plan.route_plan_id != route_plan_id or plan.group_version != party.version or not _member(party, actor_id):
            raise _plan_not_found()
        return plan

    def _plan_view(self, party: Party, plan: RoutePlan, actor_id: str) -> dict:
        """볼 때마다 한도와 비용을 다시 확인한다. 다른 사람의 장소와 개인 시간은 넣지 않는다."""
        route = _route(routes.evaluate, party.origin_id, _riders(party), self._costs, plan.detour_limit_minutes * 60, plan.order)
        me, refs = _member(party, actor_id), _refs(plan)
        mine = next(t for t in route.times if t.member_id == actor_id)
        return {"route_plan_id": plan.route_plan_id, "version": plan.version, "group_id": party.group_id, "taxi_type": party.taxi_type,
                "detour_limit_minutes": plan.detour_limit_minutes, "total_seconds": route.total_seconds,
                "is_recommended": plan.order == plan.recommended,
                "is_editable": (actor_id == party.representative_id and party.status == DRAFT and not party.is_external_pool
                                and len(plan.order) > 1),
                "recommended_order": [refs[stop_id] for stop_id in plan.recommended],
                "stops": [{"stop_ref": refs[s.stop_id], "sequence": s.sequence, "arrival_seconds": s.arrival_seconds,
                           "is_mine": s.stop_id == mine.stop_id, "name": me.dropoff.name if s.stop_id == mine.stop_id else None}
                          for s in route.stops],
                "my_time": {"arrival_seconds": mine.arrival_seconds, "direct_seconds": mine.direct_seconds, "detour_seconds": mine.detour_seconds}}
