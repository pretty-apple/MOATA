// 서버 답은 이 파일의 to... 함수에서만 읽는다. 빠진 값은 0으로 채우지 않고 null로 둔다.
// 초대는 번호나 전에 같이 탄 사람으로 만든다(invitePerson). 링크 초대(invite, createGroupSession)는 서버가 받지 않는 옛 초안이고 어느 화면도 쓰지 않는다.
// 내 일행은 화면을 열 때마다 서버에서 다시 찾는다. PartyMemory의 mine은 만들기와 수락의 답을 다음 조회까지 이어 주는 값이다.

// 순서를 바꿔도 되는지는 일행의 최신 경로 조회(can_edit_stops)로만 안다.

export type Request = <T>(method: 'GET' | 'POST' | 'PATCH' | 'DELETE', path: string, options?: {
  body?: unknown; idempotencyKey?: string; canResend?: () => boolean;
}) => Promise<T>;

export type InviteStatus = 'PENDING' | 'ACCEPTED' | 'DECLINED' | 'EXPIRED';
export type Group = {
  groupId: string;
  confirmedCount: number | null;
  members: { participantId: string | null; name: string | null; status: InviteStatus | null }[];
};
export type Invitation = { invitationId: string; expiresAt: string | null };
export type Decision = 'ACCEPTED' | 'DECLINED';
export type Dropoff = { name: string; address: string; lat: number; lng: number };
export type ResponseBody =
  | { decision: 'DECLINED' }
  | { decision: 'ACCEPTED'; dropoff: Dropoff; method_id: string; is_pool_agreed: boolean; is_mixed_agreed: boolean };
export type Stop = {
  ref: string; // 화면에서 하차지를 가리키는 이름. 서버에는 보내지 않는다
  sequence: number;
  participantIds: string[];
  isMine: boolean;
  name: string | null; // 내 하차지일 때만 있다
  arriveAt: string | null;
  detourSeconds: number | null;
};
export type Plan = {
  routePlanId: string;
  version: number;
  groupId: string | null; // 초안 응답에는 없다. 왔을 때만 일행과 맞는지 본다
  durationSeconds: number | null;
  myFareEstimateKrw: number | null;
  confirmation?: { mine: boolean; confirmed: number; total: number };
  canEditStops?: boolean; // 일행의 최신 경로 조회에만 있다. 저장이나 상세의 답에 적혀 있어도 읽지 않는다
  isRecommended: boolean | null;
  hasAllParticipants: boolean; // 모든 하차지의 참여자 ID를 알아야 순서를 보낼 수 있다
  stops: Stop[];
};

export type Mode = 'PARTY_ONLY' | 'EXTERNAL_POOL';
// ready_at은 UTC(Z)다. 화면은 항상 보낸다. 빼면 초대할 수 없는 일행이 된다
export type GroupBody = { mode: Mode; origin: Dropoff; dropoff: Dropoff; ready_at?: string };
export type Membership = { groupId: string; participantId: string };
// 접수를 기다리는 내 일행. readyAt이 null이면 출발 시각 없이 만든 옛 일행이라 초대할 수 없다
export type Current = Membership & { isRepresentative: boolean; mode: Mode; originName: string | null; origin: Dropoff | null; readyAt: string | null };
export type Companion = { participantId: string; name: string };
export type PhoneInvitation = Invitation & { phone?: string; name?: string; url: string | null };
// 이름이 없는 수락자는 지금 이용할 수 없는 계정이다. 만료는 기한이 지났지만 아직 취소하지 않은 초대다
export type RosterMember = { participantId: string; name: string | null; status: InviteStatus; isRepresentative: boolean; isMe: boolean; dropoffName: string | null; isPoolAgreed: boolean | null };
export type Roster = {
  confirmedCount: number | null; isRepresentative: boolean; canManage: boolean; myDropoff: Dropoff | null; routeVersion: number | null; members: RosterMember[];
};
export type InvitationDetail = {
  invitationId: string; inviterName: string | null; mode: Mode; originName: string; originAddress: string | null; readyAt: string | null; expiresAt: string | null;
};
// 서비스·개인정보 약관은 앱이 확인할 조회가 없어 수락할 때 서버가 본다
export type Eligibility = { isPhoneVerified: boolean; isIdentityVerified: boolean; isLocationAgreed: boolean; cards: { methodId: string; label: string }[] };

type Raw = Record<string, any>;

// 초안과 다른 답. 저장됐는지 알 수 없으므로 통신 오류처럼 같은 키로 다시 보낼 수 있게 한다
const UNREADABLE = 'UNREADABLE_ANSWER';
const unreadable = (message: string) => Object.assign(new Error(message), { code: UNREADABLE });

const isText = (value: unknown): value is string => typeof value === 'string' && value.trim() !== '';
const textOrNull = (value: unknown) => (isText(value) ? value : null);
const countOrNull = (value: unknown) => (typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null);
const timeOrNull = (value: unknown) => (isText(value) && !Number.isNaN(Date.parse(value)) ? value : null);

// 초안에서 생략할 수 있는 ID가 답에 적혀 있는데 요청한 것과 다른지 본다. 필드가 없으면 다르다고 보지 않는다
const isOther = (given: unknown, asked: string) => given !== undefined && given !== asked;

const INVITE_STATUSES: unknown[] = ['PENDING', 'ACCEPTED', 'DECLINED', 'EXPIRED'];

// 다른 사람의 하차지가 넘어가지 않게 dropoff는 읽지 않는다. 대표인지와 내 하차지는 내가 누구인지 아는 toRoster가 읽는다
function toGroup(raw: Raw, groupId: string): Group {
  if (raw?.group_id !== groupId) throw unreadable('다른 일행의 답이라 열 수 없어요.');
  if (!Array.isArray(raw.members)) throw unreadable('일행 목록을 확인할 수 없어요.');
  return {
    groupId,
    confirmedCount: countOrNull(raw.confirmed_count),
    members: raw.members.map((one: Raw) => ({
      participantId: textOrNull(one.participant_id),
      name: textOrNull(one.display_name),
      status: INVITE_STATUSES.includes(one.invite_status) ? (one.invite_status as InviteStatus) : null,
    })),
  };
}

function toInvitation(raw: Raw, groupId: string): Invitation {
  if (!isText(raw?.invitation_id) || raw.invite_status !== 'PENDING' || isOther(raw.group_id, groupId)) throw unreadable('초대가 만들어졌는지 확인하지 못했어요. 다시 시도해 주세요.');
  return { invitationId: raw.invitation_id, expiresAt: timeOrNull(raw.expires_at) };
}

const toMembership = (groupId: unknown, participantId: unknown): Membership | null => (isText(groupId) && isText(participantId) ? { groupId, participantId } : null);

function toCreated(raw: Raw): Membership {
  const me = Array.isArray(raw?.members) ? raw.members.find((one: Raw) => one?.role === 'REPRESENTATIVE') : null;
  const mine = toMembership(raw?.group_id, me?.participant_id);
  if (!mine) throw unreadable('일행이 만들어졌는지 확인하지 못했어요. 다시 시도해 주세요.');
  return mine;
}

// 빠지거나 틀린 위치는 없는 것으로 둔다
const toPlace = ({ name, address, lat, lng }: Raw): Dropoff | null =>
  isText(name) && isText(address) && isPlace({ name, address, lat, lng }) ? { name, address, lat, lng } : null;

// null은 일행이 없다는 답이다. 읽을 수 없는 답을 일행이 없는 것으로 보지 않는다
function toCurrent(raw: Raw | null): Current | null {
  if (raw === null) return null;
  const mine = toMembership(raw?.group_id, raw?.participant_id);
  const isKnown = (raw?.role === 'REPRESENTATIVE' || raw?.role === 'MEMBER') && (raw.mode === 'PARTY_ONLY' || raw.mode === 'EXTERNAL_POOL');
  if (!mine || !isKnown || (raw.ready_at !== null && !timeOrNull(raw.ready_at))) throw unreadable('내 일행을 확인할 수 없어요.');
  return {
    ...mine, isRepresentative: raw.role === 'REPRESENTATIVE', mode: raw.mode, originName: textOrNull(raw.origin?.name), origin: toPlace(raw.origin ?? {}), readyAt: raw.ready_at,
  };
}

function toCallId(raw: Raw | null): string | null {
  if (raw === null) return null;
  if (!isText(raw?.call?.call_id)) throw unreadable('진행 중인 호출이 있는지 확인할 수 없어요.');
  return raw.call.call_id;
}

// 하차지는 내 것만 읽는다. 내가 없는 목록은 내 일행의 답이 아니다
function toRoster(raw: Raw, { groupId, participantId }: Membership): Roster {
  const group = toGroup(raw, groupId);
  const members = group.members.map(({ participantId: found, name, status }, i): RosterMember => {
    if (!found || !status) throw unreadable('일행 목록을 확인할 수 없어요.');
    const isMe = found === participantId;
    return {
      participantId: found, name, status, isRepresentative: raw.members[i].role === 'REPRESENTATIVE', isMe,
      dropoffName: isMe ? textOrNull(raw.members[i].dropoff?.name) : null,
      isPoolAgreed: typeof raw.members[i].is_pool_agreed === 'boolean' ? raw.members[i].is_pool_agreed : null,
    };
  });
  const me = members.find((one) => one.isMe);
  if (!me) throw unreadable('일행 목록을 확인할 수 없어요.');
  const representatives = members.filter((one) => one.status === 'ACCEPTED' && one.isRepresentative);
  return {
    confirmedCount: group.confirmedCount, isRepresentative: me.isRepresentative, canManage: representatives.length === 1 && representatives[0] === me,
    myDropoff: toPlace(raw.members[members.indexOf(me)].dropoff ?? {}),
    routeVersion: Number.isSafeInteger(raw.route_version) && raw.route_version > 0 ? raw.route_version : null, members,
  };
}

// 서버는 참여 ID의 ptc_ 접두사를 inv_로 바꿔 초대 번호를 저장한다.
function isPendingInRoster(invitation: PhoneInvitation, roster: Roster): boolean {
  return roster.members.some(({ participantId, status }) =>
    status === 'PENDING' && participantId.startsWith('ptc_') && invitation.invitationId === `inv_${participantId.slice(4)}`);
}

function toDetail(raw: Raw, invitationId: string): InvitationDetail {
  const isKnownMode = raw?.mode === 'PARTY_ONLY' || raw?.mode === 'EXTERNAL_POOL';
  if (raw?.invitation_id !== invitationId || raw.invite_status !== 'PENDING' || !isKnownMode || !isText(raw.origin?.name)) throw unreadable('초대 내용을 확인할 수 없어요.');
  return {
    invitationId, inviterName: textOrNull(raw.inviter_name), mode: raw.mode, originName: raw.origin.name, originAddress: textOrNull(raw.origin.address),
    readyAt: timeOrNull(raw.ready_at), expiresAt: timeOrNull(raw.expires_at),
  };
}

// ID에 +가 들어 있어도 다른 하차지와 이름이 겹치지 않게 한다
const toRef = (participantIds: string[]) =>
  [...participantIds].sort().map((one) => one.replace(/[%+]/g, (letter) => encodeURIComponent(letter))).join('+');

// 요청한 경로의 ID를 알면 답의 ID와 같은지 본다. 일행은 답에서 빠질 수 있지만, 적혀 있으면 올바른 ID이고 groupId와 같아야 한다.
// 참여자 ID가 빠지거나 겹치거나 나를 찾을 수 없으면 누구의 하차지인지 모르므로 이름도 시간도 넘기지 않는다
function toPlan(raw: Raw, me?: string, routePlanId?: string, groupId?: string): Plan {
  if (!isText(raw?.route_plan_id) || (routePlanId !== undefined && raw.route_plan_id !== routePlanId)) {
    throw unreadable('요청한 경로의 답이 아니라 열 수 없어요.');
  }
  const isWrongGroup = raw.group_id !== undefined && (!isText(raw.group_id) || (groupId !== undefined && raw.group_id !== groupId));
  if (isWrongGroup) throw unreadable(REFUSED.other);
  if (!Number.isSafeInteger(raw.route_version) || raw.route_version < 0) throw unreadable('경로의 버전을 확인할 수 없어요.');
  const rawStops: Raw[] = Array.isArray(raw.stops) ? raw.stops : [];
  const sequences = new Set(rawStops.map((stop) => stop.sequence).filter(Number.isInteger));
  if (!rawStops.length || sequences.size !== rawStops.length) throw unreadable('내리는 순서를 확인할 수 없어요.');

  const stops = [...rawStops].sort((a, b) => a.sequence - b.sequence).map((stop) => {
    const ids: unknown = stop.participant_ids;
    return { stop, participantIds: Array.isArray(ids) && ids.every(isText) ? [...ids] : [] };
  });
  const everyone = stops.flatMap((one) => one.participantIds);
  const hasAllParticipants = stops.every((one) => one.participantIds.length > 0) && new Set(everyone).size === everyone.length;
  const isOwnerKnown = hasAllParticipants && me !== undefined && everyone.includes(me);
  return {
    routePlanId: raw.route_plan_id,
    version: raw.route_version,
    groupId: textOrNull(raw.group_id),
    durationSeconds: countOrNull(raw.duration_seconds),
    // 서버가 로그인한 사람의 몫만 계산해 준 값이라 내 참여자 ID를 아직 몰라도 쓸 수 있다
    myFareEstimateKrw: (isOwnerKnown || (me === undefined && hasAllParticipants)) && Number.isSafeInteger(raw.my_fare_estimate_krw) ? countOrNull(raw.my_fare_estimate_krw) : null,
    isRecommended: typeof raw.is_recommended === 'boolean' ? raw.is_recommended : null,
    hasAllParticipants,
    stops: stops.map(({ stop, participantIds }) => {
      const isMine = isOwnerKnown && participantIds.includes(me);
      return {
        ref: hasAllParticipants ? toRef(participantIds) : `#${stop.sequence}`,
        sequence: stop.sequence,
        participantIds,
        isMine,
        name: isMine ? textOrNull(stop.name) : null,
        arriveAt: isOwnerKnown ? timeOrNull(stop.arrive_at) : null,
        detourSeconds: isOwnerKnown ? countOrNull(stop.detour_seconds) : null,
      };
    }),
  };
}

export type PartyApi = ReturnType<typeof createPartyApi>;

// me는 내 참여자 ID다. 경로 조회와 순서 변경의 groupId는 보내지 않고 답이 그 일행의 것인지 볼 때만 쓴다
export function createPartyApi(request: Request) {
  const id = encodeURIComponent;

  async function answer(invitationId: string, body: ResponseBody, idempotencyKey: string): Promise<{ decision: Decision; mine: Membership | null }> {
    const raw = await request<Raw>('POST', `/customer/invitations/${id(invitationId)}/responses`, { body, idempotencyKey });
    const mine = body.decision === 'ACCEPTED' ? toMembership(raw?.group_id, raw?.participant_id) : null;
    // 수락은 어느 일행의 누구로 들어갔는지까지 알아야 확인된 것이다
    const isUnclear = raw?.invite_status !== body.decision || isOther(raw.invitation_id, invitationId) || (body.decision === 'ACCEPTED' && !mine);
    if (isUnclear) throw unreadable('응답이 저장됐는지 확인하지 못했어요. 다시 시도해 주세요.');
    return { decision: body.decision, mine };
  }

  const changeStops = async (routePlanId: string, body: Raw, idempotencyKey: string, me?: string, groupId?: string, canResend?: () => boolean) =>
    toPlan(await request<Raw>('PATCH', `/customer/route-plans/${id(routePlanId)}/stops`, { body, idempotencyKey, canResend }), me, routePlanId, groupId);
  return {
    create: async (body: GroupBody, idempotencyKey: string) => toCreated(await request<Raw>('POST', '/customer/groups', { body, idempotencyKey })),
    current: async () => toCurrent(await request<Raw | null>('GET', '/customer/groups/current')),
    currentCall: async () => toCallId(await request<Raw | null>('GET', '/customer/calls/current')),
    async invitePerson(groupId: string, to: string | Companion, idempotencyKey: string): Promise<PhoneInvitation> {
      const isPhone = typeof to === 'string';
      const body = isPhone ? { channel: 'PHONE', phone: to } : { channel: 'COMPANION', participant_id: to.participantId };
      const raw = await request<Raw>('POST', `/customer/groups/${id(groupId)}/invitations`, { body, idempotencyKey });
      return { ...toInvitation(raw, groupId), ...(isPhone ? { phone: to } : { name: to.name }), url: textOrNull(raw.invite_url) };
    },
    async companions(): Promise<Companion[]> {
      const raw = await request<Raw>('GET', '/customer/companions');
      return (Array.isArray(raw?.items) ? raw.items : []).filter((one: Raw) => isText(one?.participant_id) && isText(one.display_name))
        .map((one: Raw) => ({ participantId: one.participant_id, name: one.display_name }));
    },
    roster: async (mine: Membership) => toRoster(await request<Raw>('GET', `/customer/groups/${id(mine.groupId)}/members`), mine),
    async agreePool({ groupId, participantId }: Membership, version: number, idempotencyKey: string): Promise<void> {
      const body = { route_version: version, is_pool_agreed: true };
      const raw = await request<Raw>('POST', `/customer/groups/${id(groupId)}/pool-consent`, { body, idempotencyKey });
      const isMine = raw?.group_id === groupId && raw.participant_id === participantId && raw.route_version === version && raw.is_pool_agreed === true;
      if (!isMine) throw unreadable('동의가 저장됐는지 확인하지 못했어요. 다시 시도해 주세요.');
    },
    async remove(groupId: string, participantId: string): Promise<void> {
      const raw = await request<Raw>('DELETE', `/customer/groups/${id(groupId)}/members/${id(participantId)}`);
      if (raw?.participant_id !== participantId || raw.invite_status !== 'CANCELED') throw unreadable('일행에서 빠졌는지 확인하지 못했어요. 다시 시도해 주세요.');
    },
    detail: async (invitationId: string) => toDetail(await request<Raw>('GET', `/customer/invitations/${id(invitationId)}`), invitationId),
    async eligibility(): Promise<Eligibility> {
      const [me, terms, cards] = await Promise.all([
        request<Raw>('GET', '/customer/accounts/me'), request<Raw>('GET', '/customer/me/notification-preferences'), request<Raw>('GET', '/customer/payment-methods')]);
      return {
        isPhoneVerified: me?.phone_verified === true, isIdentityVerified: me?.identity_verified === true, isLocationAgreed: terms?.is_location_agreed === true,
        cards: (Array.isArray(cards?.items) ? cards.items : []).filter((one: Raw) => isText(one?.method_id))
          .map((one: Raw) => ({ methodId: one.method_id, label: `${textOrNull(one.card_company) ?? '카드'} ${textOrNull(one.last_four) ?? ''}`.trim() })),
      };
    },
    answer,
    // 옛 초안의 링크 초대. 서버는 400으로 거절한다
    async invite(groupId: string, idempotencyKey: string) {
      const body = { channel: 'LINK', phone: null };
      return toInvitation(await request<Raw>('POST', `/customer/groups/${id(groupId)}/invitations`, { body, idempotencyKey }), groupId);
    },
    members: async (groupId: string) => toGroup(await request<Raw>('GET', `/customer/groups/${id(groupId)}/members`), groupId),
    respond: async (invitationId: string, body: ResponseBody, idempotencyKey: string): Promise<Decision> => (await answer(invitationId, body, idempotencyKey)).decision,
    async createPlan(groupId: string, detourLimitMinutes: number, idempotencyKey: string, me?: string) {
      const body = { group_id: groupId, taxi_type: 'MEDIUM', detour_limit_minutes: detourLimitMinutes };
      return toPlan(await request<Raw>('POST', '/customer/route-plans', { body, idempotencyKey }), me, undefined, groupId);
    },
    async latestPlan(groupId: string, me?: string): Promise<Plan> {
      const raw = await request<Raw>('GET', `/customer/groups/${id(groupId)}/route-plan`);
      const plan = toPlan(raw, me, undefined, groupId);
      const { my_confirmed: mine, confirmed_count: confirmed, total_count: total } = raw;
      if (!plan.hasAllParticipants || (me !== undefined && !plan.stops.some(s => s.isMine))
        || typeof mine !== 'boolean' || !Number.isSafeInteger(confirmed) || !Number.isSafeInteger(total)
        || total !== plan.stops.flatMap(s => s.participantIds).length
        || confirmed < (mine ? 1 : 0) || confirmed > (mine ? total : total - 1)
        || raw.status !== (confirmed === total ? 'CONFIRMED' : 'DRAFT')) throw unreadable(REFUSED.old);
      return { ...plan, groupId, confirmation: { mine, confirmed, total }, canEditStops: raw.can_edit_stops === true };
    },
    readPlan: async (routePlanId: string, me?: string, groupId?: string) =>
      toPlan(await request<Raw>('GET', `/customer/route-plans/${id(routePlanId)}`), me, routePlanId, groupId),
    // participantIds는 내리는 순서대로 펼친 참여자 전체다
    editStops: (routePlanId: string, version: number, participantIds: string[], idempotencyKey: string, me?: string, groupId?: string, canResend?: () => boolean) =>
      changeStops(routePlanId, { route_version: version, participant_ids: participantIds, is_reset: false }, idempotencyKey, me, groupId, canResend),
    resetStops: (routePlanId: string, version: number, idempotencyKey: string, me?: string, groupId?: string, canResend?: () => boolean) =>
      changeStops(routePlanId, { route_version: version, is_reset: true }, idempotencyKey, me, groupId, canResend),
    // 내가 이 버전을 확인했다는 것만 남긴다. 외부 동승 동의는 따로 받는다
    confirmPlan: async (routePlanId: string, version: number, idempotencyKey: string, me?: string, groupId?: string) =>
      toPlan(await request<Raw>('POST', `/customer/route-plans/${id(routePlanId)}/confirmations`, { body: { route_version: version }, idempotencyKey }), me, routePlanId, groupId),
  };
}

export type FailureKind = 'retry' | 'forbidden' | 'gone' | 'conflict' | 'invalid';

const statusOf = (error: unknown) => (error as { status?: unknown } | null)?.status;
const codeOf = (error: unknown) => String((error as { code?: unknown } | null)?.code ?? '');

export function failureKind(error: unknown): FailureKind {
  const status = statusOf(error);
  if (typeof status !== 'number' || status === 0 || status === 408 || status === 429 || status >= 500) return 'retry';
  if (status === 401 || status === 403) return 'forbidden';
  if (status === 404 || status === 410) return 'gone';
  return status === 409 ? 'conflict' : 'invalid';
}

const isLost = (kind: FailureKind) => kind === 'forbidden' || kind === 'gone';

// 일행이 없어졌거나 나만 빠졌다. 로그인이 끊긴 401은 일행에서 빠진 것이 아니다
const isOut = (error: unknown) => failureKind(error) === 'gone' || codeOf(error) === 'NOT_GROUP_MEMBER';

// 서버가 이 키의 응답을 처리하고 거절했다. 401은 키를 보기 전의 답이라, 앞서 보낸 것이 저장됐는지는 여전히 모른다
const isRefused = (error: unknown) => failureKind(error) !== 'retry' && statusOf(error) !== 401;

// 휴대폰의 시간대가 달라도 한국 시각으로 보여 준다
export const timeText = (at: string | null) => (at ? new Date(at).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul' }) : '제공되지 않음');

const digitsOf = (text: string) => text.replace(/[^0-9]/g, '');
export const isMobile = (text: string) => /^010[0-9]{8}$/.test(digitsOf(text));
export const firstMobile = (numbers: string[]) => numbers.map((one) => digitsOf(one).replace(/^820?/, '0')).find(isMobile) ?? null;

export function timeInput(text: string): string {
  const d = digitsOf(text).slice(0, 4);
  return d.length > 2 ? `${d.slice(0, 2)}:${d.slice(2)}` : d;
}

// 한국 날짜 8자리와 시각 4자리(24시간)를 UTC로 바꾼다. 휴대폰의 시간대를 쓰지 않는다. 없는 날짜나 시각이면 null이다
export function toReadyAt(day: string, time: string): string | null {
  const [d, t] = [digitsOf(day), digitsOf(time)];
  if (d.length !== 8 || t.length !== 4) return null;
  const wall = `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6)}T${t.slice(0, 2)}:${t.slice(2)}:00`;
  const at = new Date(`${wall}Z`);
  if (Number.isNaN(at.getTime()) || !at.toISOString().startsWith(wall)) return null; // 2월 30일이나 24시는 다음 날로 넘겨 읽힌다
  return new Date(at.getTime() - 9 * 3600_000).toISOString().replace('.000Z', 'Z');
}

// 입력란 아래에 보일 말. readyAt이 있을 때만 만들 수 있다. 마지막 판단은 서버가 자기 시각으로 한다
export function checkReady(day: string, time: string, now: number): { readyAt: string | null; hint: string } {
  if (!day && !time) return { readyAt: null, hint: '' };
  if (digitsOf(day).length !== 8 || digitsOf(time).length !== 4) return { readyAt: null, hint: '날짜 8자리와 시각 4자리(24시간)를 모두 입력해 주세요.' };
  const readyAt = toReadyAt(day, time);
  if (!readyAt) return { readyAt: null, hint: '없는 날짜나 시각이에요.' };
  return Date.parse(readyAt) > now ? { readyAt, hint: `${timeText(readyAt)}에 출발해요.` } : { readyAt: null, hint: '이미 지난 시각이에요.' };
}

export const failureText =(error: unknown) =>
  (typeof statusOf(error) === 'number' || codeOf(error) === UNREADABLE) && error instanceof Error ? error.message : '잠시 후 다시 시도해 주세요.';

export type Readiness = {
  isPhoneVerified: boolean;
  hasRequiredConsents: boolean;
  isPaymentReady: boolean;
  methodId: string | null;
  dropoff: Dropoff | null;
  needsPoolConsent: boolean;
  needsMixedConsent: boolean;
};
export type Agreed = { pool: boolean; mixed: boolean };

// 확인하는 기능이 연결되지 않았으면 이 값이다. 수락은 막히고 거절만 할 수 있다
export const NOT_READY: Readiness = {
  isPhoneVerified: false, hasRequiredConsents: false, isPaymentReady: false, methodId: null, dropoff: null, needsPoolConsent: true, needsMixedConsent: true,
};

// 확인한 값은 화면이 받은 그 초대에만 쓴다. 번호를 바꾸거나 직접 입력한 초대는 확인하지 않은 것으로 본다
export const readinessFor = (givenId: string, targetId: string, ready: Readiness): Readiness =>
  givenId.trim() && givenId.trim() === targetId.trim() ? ready : NOT_READY;

const isPlace = (place: Dropoff | null): place is Dropoff =>
  !!place && !!place.name.trim() && !!place.address.trim()
  && Number.isFinite(place.lat) && Math.abs(place.lat) <= 90 && Number.isFinite(place.lng) && Math.abs(place.lng) <= 180;

export function acceptBlockers(ready: Readiness, agreed: Agreed): string[] {
  return [
    ready.isPhoneVerified ? '' : '휴대폰 인증',
    ready.hasRequiredConsents ? '' : '필수 약관 동의',
    isPlace(ready.dropoff) ? '' : '내 하차지',
    ready.isPaymentReady && isText(ready.methodId) ? '' : '결제수단',
    ready.needsPoolConsent && !agreed.pool ? '외부 동승 동의' : '',
    ready.needsMixedConsent && !agreed.mixed ? '혼성 동승 동의' : '',
  ].filter(Boolean);
}

export function acceptBody(ready: Readiness, agreed: Agreed): ResponseBody {
  const { dropoff, methodId } = ready;
  if (acceptBlockers(ready, agreed).length || !dropoff || !isText(methodId)) throw new Error('확인하지 않은 것이 있어 수락할 수 없다');
  const { name, address, lat, lng } = dropoff;
  return { decision: 'ACCEPTED', dropoff: { name, address, lat, lng }, method_id: methodId.trim(), is_pool_agreed: agreed.pool, is_mixed_agreed: agreed.mixed };
}

// 로그인 한 번 동안 화면보다 오래 남길 것. 결과를 모르는 POST의 키(대상과 본문별), 결과를 모르는 초대 응답과 만들기, 서버가 알려 준 내 일행·참여 ID다
// isLive가 false면 로그인이 바뀌어 버린 기억이다. 늦게 온 답을 여기에도 화면에도 쓰지 않고, 이 기억으로 새로 보내지도 않는다
export type PartyMemory = {
  keys: Map<string, string>; unsure: Map<string, { invitationId: string; body: ResponseBody }>; creating: GroupBody | null; mine: Membership | null;
  deniedRepresentatives: Set<string>;
  representativeDenied: Set<(participantId: string) => void>;
  isLive: () => boolean;
};
export const newMemory = (isLive = () => true): PartyMemory => ({
  keys: new Map(), unsure: new Map(), creating: null, mine: null, deniedRepresentatives: new Set(), representativeDenied: new Set(), isLive,
});

// 이 초대에 보냈지만 결과를 모르는 응답. 초대가 닫혔어도 이 본문을 다시 보내면 같은 키로 가서 처음 결과를 받는다
export const unsureAnswer = (memory: PartyMemory, invitationId: string): ResponseBody | null =>
  [...memory.unsure.values()].find((one) => one.invitationId === invitationId)?.body ?? null;

type Login = { session: unknown; base: PartyMemory; accounts: Map<string, PartyMemory>; isLive: () => boolean };

// 로그인 하나의 기억을 모두 여기서 만들고 갖고 있다가, 로그인이 바뀌면 한꺼번에 비운다.
// 기본 기억은 그 로그인에서 처음 온 계정이 함께 쓰고, 로그인 번호가 같은데 계정이 다르면 따로 둔다.
// current는 지금 로그인을 알려 준다. 주면 지난 로그인으로 불러도 지금 기억을 비우지 않고, 이미 버린 기억을 돌려준다
export function createMemories(current?: () => unknown) {
  const isNow = (session: unknown) => !current || current() === session;
  const open = (session: unknown): Login => {
    const isLive = () => login === opened && isNow(session);
    const opened: Login = { session, base: newMemory(isLive), accounts: new Map(), isLive };
    return opened;
  };
  let login: Login = open(undefined);
  return (session: unknown, accountId?: string): PartyMemory => {
    if (session !== login.session) {
      if (!isNow(session)) return newMemory(() => false);
      for (const memory of [login.base, ...login.accounts.values()]) {
        memory.keys.clear();
        memory.unsure.clear();
        memory.creating = null;
        memory.mine = null;
        memory.deniedRepresentatives.clear();
        memory.representativeDenied.clear();
      }
      login = open(session);
    }
    if (accountId === undefined) return login.base;
    const memory = login.accounts.get(accountId) ?? (login.accounts.size ? newMemory(login.isLive) : login.base);
    login.accounts.set(accountId, memory);
    return memory;
  };
}

// 자격 조회. 기다리는 동안 로그인이 바뀌었으면 성공도 실패도 알리지 않는다
export async function readEligibility(api: PartyApi, memory: PartyMemory): Promise<Eligibility | null> {
  if (!memory.isLive()) return null;
  try {
    const found = await api.eligibility();
    return memory.isLive() ? found : null;
  } catch (error) {
    if (memory.isLive()) throw error;
    return null;
  }
}

// 초안 응답에 없어 화면이 따로 받는 값. 모르면 신청으로 넘어갈 수 없다
export type Viewer = { isRepresentative?: boolean; isGroupOnly?: boolean; isBeforeRequest?: boolean };

// 서버가 이 경로를 바꿔도 된다고 분명히 답한 때만 연다. viewer의 값은 막는 데만 쓰고, 서버의 답을 대신하지 않는다
export const canChangePlan = (plan: Plan, viewer: Viewer) =>
  plan.canEditStops === true && plan.stops.length > 1
  && viewer.isRepresentative !== false && viewer.isGroupOnly !== false && viewer.isBeforeRequest !== false;

export const hasSameStops = (order: string[], plan: Plan) =>
  JSON.stringify([...order].sort()) === JSON.stringify(plan.stops.map((stop) => stop.ref).sort());

export function moveStop(order: string[], index: number, step: 1 | -1): string[] {
  const to = index + step;
  if (to < 0 || to >= order.length) return order;
  const next = [...order];
  [next[index], next[to]] = [next[to], next[index]];
  return next;
}

type Outcome<T> = { ok: true; value: T } | { ok: false; error: unknown };

// 한 화면의 요청을 관리한다. 저장은 한 번에 하나만 보내고, 화면을 떠나거나 대상이 바뀌거나 권한을 잃은 뒤에 온 답은 버린다.
// 답을 화면에 전하지 못한 요청의 키는 남겨 두어, 같은 내용을 다시 보내면 서버가 처음 결과를 준다.
// 로그인이 바뀌어 기억을 버렸으면(isLive) 화면이 아직 남아 있어도 답을 버린다.
function createScope(newKey: () => string, keys = new Map<string, string>(), isLive = () => true) {
  let turn = 0;
  let busy = false;
  const mark = () => {
    const mine = turn;
    return () => turn === mine && isLive();
  };
  return {
    mark,
    isBusy: () => busy,
    enter() {
      turn++;
      return () => void turn++;
    },
    // 권한을 잃었다. 그 전에 시작한 저장과 조회는 성공해도 화면에 쓰지 않는다
    revoke: () => void turn++,
    // 결과를 기억에 옮겼다. 화면에 전하지 못했어도 같은 내용의 다음 요청은 새 요청이다
    forget: (input: unknown[]) => void keys.delete(JSON.stringify(input)),
    // 이 값들로 시작하는 요청을 모두 잊는다. 앞의 결과가 이미 끝난 일이 됐을 때 같은 내용을 새 요청으로 보내기 위해서다
    forgetAll(head: unknown[]) {
      const start = `${JSON.stringify(head).slice(0, -1)},`;
      for (const name of [...keys.keys()]) if (name.startsWith(start)) keys.delete(name);
    },
    // 답이 아니라 답을 꺼내는 함수를 준다. await가 끝나고 호출한 쪽이 이어지기 전에도 화면이 바뀔 수 있어,
    // 호출한 쪽이 await 바로 뒤에 불러 화면 확인, 키 정리, 결과 사용을 끊김 없이 한다. 버릴 답이면 null이고 키는 남는다
    async send<T>(input: unknown[], call: (key: string) => Promise<T>): Promise<() => Outcome<T> | null> {
      const name = JSON.stringify(input);
      const key = keys.get(name) ?? newKey();
      const isCurrent = mark();
      keys.set(name, key);
      busy = true;
      const settle = (outcome: Outcome<T>) => () => {
        busy = false;
        if (!isCurrent()) return null;
        if (outcome.ok || codeOf(outcome.error) === 'IDEMPOTENCY_KEY_REUSED') keys.delete(name);
        return outcome;
      };
      try {
        return settle({ ok: true, value: await call(key) });
      } catch (error) {
        return settle({ ok: false, error });
      }
    },
  };
}

export type GroupState = { group: Group | null; invitation: Invitation | null; isLoading: boolean; isSending: boolean; error: string };
export const EMPTY_GROUP: GroupState = { group: null, invitation: null, isLoading: false, isSending: false, error: '' };

export function createGroupSession(api: PartyApi, groupId: string, newKey: () => string, show: (state: GroupState) => void) {
  const scope = createScope(newKey);
  let state = EMPTY_GROUP;
  let loads = 0;
  let isShut = false; // 볼 수 없다는 답을 받았다. 새 조회가 성공해야 풀린다
  let made: Invitation | null = null; // 마지막으로 만든 초대. 볼 수 없는 동안 만들었으면 새 조회가 성공한 뒤에 보여 준다
  const set = (change: Partial<GroupState>) => show((state = { ...state, ...change }));

  // 볼 수 없는 일행의 초대도 남기지 않는다
  function lose() {
    scope.revoke();
    loads++;
    isShut = true;
    made = null;
    set({ group: null, invitation: null, isLoading: false });
  }

  // 가장 최근 조회만 화면을 바꾼다. 실패하면 report로 바로 알린다.
  // 오류를 돌려주면 호출한 쪽이 이어지기 전에 새 조회가 시작돼, 그 조회가 성공해도 옛 오류가 남을 수 있다
  async function refresh(report: (error: unknown) => void): Promise<void> {
    const isCurrent = scope.mark();
    const mine = ++loads;
    set({ isLoading: true });
    try {
      const group = await api.members(groupId);
      if (!isCurrent() || mine !== loads) return;
      isShut = false;
      set({ group, invitation: made, isLoading: false });
    } catch (error) {
      if (!isCurrent() || mine !== loads) return;
      if (isLost(failureKind(error))) lose();
      else set({ isLoading: false });
      report(error);
    }
  }

  return {
    enter() {
      const leave = scope.enter();
      set({ isLoading: false, error: '' });
      return leave;
    },
    async load() {
      set({ error: '' });
      await refresh((error) => set({ error: state.error || failureText(error) })); // 이미 있는 오류는 이 조회를 시작한 뒤에 생긴 것이다
    },
    async invite() {
      if (state.isSending) return; // 초대한 뒤 목록을 다시 읽는 동안도 막는다
      made = null;
      set({ isSending: true, error: '', invitation: null });
      const outcome = (await scope.send(['invite', groupId], (key) => api.invite(groupId, key)))();
      if (outcome) { // 없으면 버린 초대라 목록도 다시 읽지 않는다
        const kind = outcome.ok ? null : failureKind(outcome.error);
        if (outcome.ok) made = outcome.value;
        if (kind === 'forbidden') lose();
        set({ error: outcome.ok ? '' : failureText(outcome.error), invitation: isShut ? null : made });
        if (kind !== 'retry') {
          await refresh((error) => {
            if (!outcome.ok) return; // 초대하지 못한 이유를 남긴다
            const isKept = failureKind(error) === 'retry';
            set({ error: isKept ? `초대는 만들었지만 일행 목록을 다시 읽지 못했어요. ${failureText(error)}` : failureText(error) });
          });
        }
      }
      set({ isSending: false });
    },
  };
}

export type ResponseState = { result: Decision | null; isClosed: boolean; isCardLost: boolean; isSending: boolean; error: string };
export const EMPTY_RESPONSE: ResponseState = { result: null, isClosed: false, isCardLost: false, isSending: false, error: '' };

const CLOSED = ['INVITATION_EXPIRED', 'INVITATION_ALREADY_ANSWERED', 'GROUP_ALREADY_REQUESTED'];

export function createResponseSession(api: PartyApi, newKey: () => string, show: (state: ResponseState) => void, memory = newMemory()) {
  const scope = createScope(newKey, memory.keys, memory.isLive);
  let state = EMPTY_RESPONSE;
  const set = (change: Partial<ResponseState>) => {
    if (memory.isLive()) show((state = { ...state, ...change }));
  };
  return {
    // 화면에 들어올 때와 초대 번호를 바꿀 때 부른다. 이미 받은 결과는 다시 들어와도 그대로 보여 준다
    enter() {
      const leave = scope.enter();
      set({ isClosed: false, isCardLost: false, isSending: scope.isBusy(), error: '' });
      return leave;
    },
    async respond(invitationId: string, body: ResponseBody) {
      if (scope.isBusy() || !memory.isLive()) return;
      const input = ['respond', invitationId, body];
      const name = JSON.stringify(input);
      memory.unsure.set(name, { invitationId, body }); // 답을 화면에 전할 때까지 남긴다. 다시 보내는 것은 사용자가 누를 때뿐이다
      set({ isSending: true, isCardLost: false, error: '' });
      const outcome = (await scope.send(input, async (key) => {
        const { decision, mine } = await api.answer(invitationId, body, key);
        if (mine && memory.isLive()) memory.mine = mine; // 화면을 떠났어도 수락은 저장됐다. 로그인이 바뀌었으면 쓰지 않는다
        return decision;
      }))();
      if (outcome?.ok) {
        // 초대 하나에는 한 번만 답할 수 있다. 하나가 확인됐으면 다른 응답은 저장되지 않았다
        for (const [other, one] of [...memory.unsure]) if (one.invitationId === invitationId) memory.unsure.delete(other);
      } else if (outcome && isRefused(outcome.error)) memory.unsure.delete(name);
      set({ isSending: false });
      if (outcome?.ok) set({ result: outcome.value });
      else if (outcome) {
        const code = codeOf(outcome.error);
        // 카드를 찾지 못한 404는 초대가 닫힌 것이 아니다. 다른 카드로 다시 답할 수 있다
        const isCardLost = code === 'PAYMENT_METHOD_NOT_FOUND';
        const isClosed = (failureKind(outcome.error) === 'gone' && !isCardLost) || CLOSED.includes(code);
        set({ isClosed, isCardLost, error: failureText(outcome.error) });
      }
    },
  };
}

export type DetailState = { detail: InvitationDetail | null; isLoading: boolean; error: string };
export const EMPTY_DETAIL: DetailState = { detail: null, isLoading: false, error: '' };

// 마지막에 확인한 초대만 보여 준다. 번호를 바꾸거나 로그인이 바뀌면 앞 초대의 내용과 늦은 답을 버린다
export function createDetailSession(api: PartyApi, show: (state: DetailState) => void, isLive = () => true) {
  let turn = 0;
  return {
    clear() {
      turn++;
      show(EMPTY_DETAIL);
    },
    async load(invitationId: string) {
      if (!isLive()) return;
      const mine = ++turn;
      show({ ...EMPTY_DETAIL, isLoading: true });
      try {
        const detail = await api.detail(invitationId);
        if (mine === turn && isLive()) show({ ...EMPTY_DETAIL, detail });
      } catch (error) {
        if (mine === turn && isLive()) show({ ...EMPTY_DETAIL, error: failureText(error) });
      }
    },
  };
}

// isChecked는 서버가 일행과 호출을 모두 답했다는 뜻이다. false면 일행이 없다고 보지 않는다. canEdit은 목록까지 읽은 뒤에도 같은 일행인 것을 다시 확인했을 때만 true다
export type PartyState = {
  mine: Membership | null; current: Current | null; roster: Roster | null; callId: string | null; invitation: PhoneInvitation | null;
  isChecked: boolean; canEdit: boolean; isLoading: boolean; isSending: boolean; error: string; notice: string;
};
const NO_GROUP = { mine: null, current: null, roster: null, invitation: null, canEdit: false, isLoading: false };
export const EMPTY_PARTY: PartyState = { ...NO_GROUP, callId: null, isChecked: false, isSending: false, error: '', notice: '' };

const isSame = (one: Membership, other: Membership) => one.groupId === other.groupId && one.participantId === other.participantId;
// 서버의 409처럼 다룬다. 고치기를 멈추고 다시 읽는다
const changed = () => Object.assign(new Error('일행이 바뀌었어요. 지금 상태를 확인하고 다시 시도해 주세요.'), { status: 409, code: 'GROUP_CHANGED' });

// 내 일행 화면: 찾기, 만들기, 구성원 조회, 초대, 제외, 나가기. 저장한 결과는 화면이 사라졌어도 memory에 남긴다
export function createPartySession(api: PartyApi, memory: PartyMemory, newKey: () => string, show: (state: PartyState) => void) {
  const scope = createScope(newKey, memory.keys, memory.isLive);
  let state: PartyState = { ...EMPTY_PARTY, mine: memory.mine };
  let loads = 0;
  let isOpen = false;
  const set = (change: Partial<PartyState>) => {
    if (memory.isLive()) show((state = { ...state, ...change }));
  };
  const closeRepresentativeEdit = (participantId: string) => {
    if (state.current?.participantId !== participantId || !state.current.isRepresentative) return;
    const roster = state.roster && { ...state.roster, canManage: false };
    set({ roster, canEdit: false, invitation: null });
  };

  // 만들기의 결과가 정해졌다. 일행을 끝낸 뒤 같은 내용으로 다시 만들면 새 요청이어야 한다
  function settleCreate() {
    memory.creating = null;
    scope.forgetAll(['create']);
  }

  // 내 일행 → 진행 중인 호출 → 구성원 → 내 일행 순으로 서버에서 다시 찾는다. 하나라도 읽지 못하면 일행이 없다고 하지 않고, 끝까지 읽기 전에는 고치지 못한다.
  // 읽는 사이 일행이 바뀌면 조합 조회를 한 번 더 한다. 두 번째에도 바뀌면 편집을 닫고 새로고침을 기다린다.
  // saved는 앞에서 저장한 것이 있을 때 붙이는 말이다. 저장은 됐는데 목록만 읽지 못한 것을 저장 실패로 보이지 않게 한다
  async function refresh(saved = '', invitation = state.invitation, mayRetry = true): Promise<void> {
    if (!memory.isLive()) return;
    const known = memory.mine;
    const turn = ++loads;
    const isCurrent = scope.mark();
    const isLatest = () => isCurrent() && turn === loads;
    let listed: Membership | null = null; // 구성원을 물어본 일행
    set({ mine: known, callId: null, invitation: null, isChecked: false, isLoading: true, canEdit: false });
    try {
      const current = await api.current();
      if (!isLatest()) return;
      const callId = await api.currentCall();
      if (!isLatest()) return;
      if (memory.mine !== known) throw changed(); // 앞 화면에서 보낸 만들기나 수락이 그사이 저장됐다
      if (callId || !current) {
        memory.mine = null;
        if (callId) settleCreate();
        return set({ ...NO_GROUP, callId, isChecked: true });
      }
      settleCreate();
      const isKept = known !== null && isSame(known, current);
      const mine: Membership = isKept ? known : { groupId: current.groupId, participantId: current.participantId };
      memory.mine = listed = mine;
      set({ mine, current, ...(isKept ? {} : { roster: null }) });
      const roster = await api.roster(mine);
      if (!isLatest()) return;
      if (roster.isRepresentative !== current.isRepresentative) throw changed();
      const last = await api.current();
      if (!isLatest()) return;
      const isStill = last !== null && isSame(last, current) && last.isRepresentative === current.isRepresentative;
      // 기다리는 사이 앞 화면의 저장이 기억을 다른 참여로 바꿨어도 이 목록은 옛것이다
      if (!isStill || !memory.mine || !isSame(memory.mine, mine)) throw changed();
      // 권한 거부 뒤 목록에 비활성 대표가 숨을 수 있어, 같은 참여 ID의 대표 편집을 다시 열지 않는다.
      const canManage = roster.canManage && !memory.deniedRepresentatives.has(mine.participantId);
      const verifiedInvitation = isKept && canManage && invitation && isPendingInRoster(invitation, roster) ? invitation : null;
      set({
        current: last, roster: { ...roster, canManage }, invitation: verifiedInvitation,
        isChecked: true, canEdit: !last.isRepresentative || canManage, isLoading: false,
        ...(isKept && invitation && !verifiedInvitation ? { notice: '지금 전할 수 없는 초대예요.' } : {}),
      });
    } catch (error) {
      if (!isLatest()) return;
      const isChanged = codeOf(error) === 'GROUP_CHANGED';
      if (listed && (isChanged || isOut(error)) && memory.mine === listed) memory.mine = null; // 대표가 나를 뺐거나 일행이 끝났거나, 읽는 사이 바뀌었다
      if (statusOf(error) === 401) {
        return set({ ...NO_GROUP, callId: null, isChecked: false, error: failureText(error), notice: '' });
      }
      const isHidden = isChanged || isLost(failureKind(error));
      if (mayRetry && isChanged) {
        set({ mine: memory.mine, current: null, roster: null });
        return refresh(saved, null, false);
      }
      set({
        mine: memory.mine, ...(isHidden ? { current: null, roster: null, invitation: null } : {}), isChecked: false, isLoading: false,
        error: state.error || `${saved}${failureText(error)}`,
      });
    }
  }

  // 고치기 직전에 화면이 본 일행이 지금도 내 일행인지 다시 본다. 달라졌으면 아무것도 보내지 않는다
  async function confirm(seen: Current): Promise<void> {
    const now = await api.current();
    if (!memory.isLive() || !now || !isSame(now, seen) || now.isRepresentative !== seen.isRepresentative) throw changed();
    if (now.isRepresentative && memory.deniedRepresentatives.has(now.participantId)) throw changed();
  }

  async function edit<T>(seen: Current, send: () => Promise<T>): Promise<T> {
    await confirm(seen);
    try {
      return await send();
    } catch (error) {
      // 화면의 응답을 버리기 전, 서버가 거부한 참여자의 상태를 같은 로그인에서만 기억한다.
      if (memory.isLive() && codeOf(error) === 'NOT_GROUP_REPRESENTATIVE') {
        memory.deniedRepresentatives.add(seen.participantId);
        for (const notify of memory.representativeDenied) notify(seen.participantId);
      }
      throw error;
    }
  }

  async function finish(outcome: Outcome<unknown> | null, saved: string, notice: string, invitation?: PhoneInvitation): Promise<void> {
    if (!isOpen) return;
    set({ isSending: false, mine: memory.mine });
    if (!outcome) return refresh(); // 떠났다가 돌아온 화면은 그사이 저장된 것을 다시 읽는다
    if (outcome.ok) {
      set({ notice, isChecked: false });
      return refresh(saved, invitation);
    }
    const error = outcome.error;
    if (statusOf(error) === 401) return set({ ...NO_GROUP, callId: null, isChecked: false, error: failureText(error), notice: '' });
    set({ error: failureText(error) });
    if (failureKind(error) !== 'retry') await refresh(); // 거절됐으면 보고 있던 목록이 옛것일 수 있다
  }

  return {
    enter() {
      const leave = scope.enter();
      isOpen = true;
      memory.representativeDenied.add(closeRepresentativeEdit);
      set({ mine: memory.mine, canEdit: false, isLoading: false, isSending: scope.isBusy(), error: '', notice: '' });
      return () => {
        isOpen = false;
        memory.representativeDenied.delete(closeRepresentativeEdit);
        leave();
      };
    },
    async load() {
      set({ error: '' });
      await refresh();
    },
    callToOpen() {
      return isOpen && memory.isLive() && state.isChecked && !state.isLoading ? state.callId : null;
    },
    async create(body: GroupBody) {
      if (scope.isBusy() || !memory.isLive()) return;
      if (memory.mine) return refresh(); // 앞 화면에서 보낸 만들기가 늦게 끝났다
      const input = ['create', body];
      memory.creating = body; // 결과를 알 때까지 처음 시각과 본문을 그대로 남긴다. 다시 보내는 것은 사용자가 누를 때뿐이다
      set({ isSending: true, error: '', notice: '' });
      const outcome = (await scope.send(input, async (key) => {
        const made = await api.create(body, key);
        if (!memory.isLive()) return; // 로그인이 바뀌었다. 앞 계정의 참여를 남기지 않는다
        memory.mine = made;
        memory.creating = null;
        scope.forget(input);
      }))();
      if (outcome && !outcome.ok && isRefused(outcome.error)) memory.creating = null;
      await finish(outcome, '일행은 만들었지만 목록을 읽지 못했어요. ', '일행을 만들었어요.');
    },
    async invite(to: string | Companion) {
      const seen = state.current;
      if (scope.isBusy() || !state.canEdit || !state.roster?.canManage || !seen || !memory.isLive()) return;
      set({ isSending: true, invitation: null, error: '', notice: '' });
      const outcome = (await scope.send(['invite', seen.groupId, typeof to === 'string' ? to : to.participantId], (key) =>
        edit(seen, () => api.invitePerson(seen.groupId, to, key))))();
      await finish(outcome, '초대는 만들었지만 목록을 다시 읽지 못했어요. ', '초대를 만들었어요.', outcome?.ok ? outcome.value : undefined);
    },
    async remove(participantId: string) {
      const mine = memory.mine;
      const seen = state.current;
      if (scope.isBusy() || !state.canEdit || !mine || !seen || !memory.isLive()) return;
      const isMe = participantId === mine.participantId;
      if (!isMe && !state.roster?.canManage) return;
      set({ isSending: true, error: '', notice: '' });
      const outcome = (await scope.send(['remove', mine.groupId, participantId], async () => {
        await edit(seen, () => api.remove(mine.groupId, participantId));
        if (!memory.isLive()) return;
        scope.forgetAll(['invite', mine.groupId]); // 취소한 초대의 옛 결과를 다시 받지 않게, 같은 번호의 다음 초대는 새 요청으로 보낸다
        if (isMe && memory.mine === mine) memory.mine = null;
      }))();
      if (outcome?.ok) set({ invitation: null }); // 방금 뺀 줄이 보여 주던 초대일 수 있다
      await finish(outcome, '일행에서 뺐지만 목록을 다시 읽지 못했어요. ', isMe ? '일행에서 나왔어요.' : '일행에서 뺐어요.');
    },
  };
}

// seen보다 낮은 버전은 옛 답이다. 계획을 새로 만들어도 서버의 버전은 이어서 올라간다
// canReload는 받은 적 있는 경로를 다시 읽을 수 있다는 뜻이다. 권한을 잃어 plan이 없어도 참일 수 있다
export type PlanState = { plan: Plan | null; seen: number; canReload: boolean; canCreate: boolean; isLoading: boolean; isSending: boolean; error: string };
export const EMPTY_PLAN: PlanState = { plan: null, seen: 0, canReload: false, canCreate: false, isLoading: false, isSending: false, error: '' };

const REFUSED = {
  other: '다른 일행의 경로라 열 수 없어요.',
  gone: '사라진 경로예요. 경로를 다시 만들어 주세요.',
  old: '최신 경로를 확인하지 못했어요. 다시 시도해 주세요.',
};

export function createPlanSession(api: PartyApi, groupId: string, newKey: () => string, show: (state: PlanState) => void, me?: string) {
  const scope = createScope(newKey);
  let state = EMPTY_PLAN;
  let loads = 0; // 조회의 세대. 마지막 조회만 화면을 바꾼다
  let byGroup = false;
  let active = false;
  let isOpened = false; // 다음 화면을 열었다. 화면에 다시 들어와야 풀린다
  let known: string | undefined; // 마지막으로 받은 경로. 볼 수 없게 되어도(403) 다시 읽을 수 있게 남긴다
  let isShut = false; // 볼 수 없다는 답을 받았다. 새 조회가 성공해야 풀린다
  const gone = new Set<string>(); // 사라진 경로(404). ID는 다시 쓰이지 않으므로 되살리지 않는다
  let isReadError = false; // 지금 보이는 오류가 조회에서 왔다. 다음 조회가 성공하면 지우고, 저장 오류는 지우지 않는다
  const set = (change: Partial<PlanState>) => {
    if (change.error !== undefined) isReadError = false;
    show((state = { ...state, ...change }));
  };
  // 경로가 남아 있으면 직접 읽었든 저절로 읽었든 저장 오류를 덮지 않는다. 문구가 같을 수 있어 어디서 온 오류인지로 가린다
  const setReadError = (error: string) => {
    if (state.plan && state.error && !isReadError) return;
    set({ error });
    isReadError = true;
  };

  // 'old'면 최신 경로를 다시 읽어야 한다. 볼 수 없는 동안 새로 저장한 경로도 ID만 기억하고 조회로 확인한다
  function take(plan: Plan, isRead = false): keyof typeof REFUSED | 'taken' {
    if (plan.groupId !== null && plan.groupId !== groupId) return 'other';
    if (gone.has(plan.routePlanId)) return 'gone';
    if (plan.version < state.seen) return 'old';
    known = plan.routePlanId;
    if (isShut && !isRead) {
      set({ seen: plan.version, canReload: true });
      return 'old';
    }
    isShut = false;
    set({ plan, seen: plan.version, canReload: true, canCreate: false });
    return 'taken';
  }

  // 요청했던 경로만 지운다. 그사이 다른 경로를 받았으면 그대로 둔다.
  // 사라진 것(gone)은 그 ID만의 일이라 진행 중인 저장을 두고, 권한을 잃으면(forbidden) 진행 중인 요청을 모두 버린다
  function lose(kind: FailureKind, routePlanId: string | undefined) {
    if (!isLost(kind)) return;
    if (kind === 'gone') {
      if (routePlanId === undefined) return; // 어느 경로가 사라졌는지 모르므로 진행 중인 조회도 둔다
      gone.add(routePlanId);
    }
    if (known !== undefined && known !== routePlanId) return;
    if (kind === 'gone') known = undefined;
    else {
      isShut = true;
      scope.revoke();
    }
    cancelReads();
    set({ plan: null, canReload: known !== undefined || byGroup, canCreate: kind === 'gone' && state.canCreate });
  }

  // 시작했거나 진행 중인 조회를 모두 옛것으로 만든다
  function cancelReads() {
    loads++;
    set({ isLoading: false });
  }

  // 보여 줄 오류를 report로 바로 알린다. 돌려주면 호출한 쪽이 이어지기 전에 시작한 새 조회에 옛 오류가 남을 수 있다.
  // 옛 조회면 성공도 실패도 버리고 로딩 표시도 건드리지 않는다
  async function refresh(routePlanId: string, report?: (error: string) => void): Promise<void> {
    const isCurrent = scope.mark();
    const mine = ++loads;
    let error = '';
    set({ isLoading: true });
    try {
      const plan = await api.readPlan(routePlanId, me, groupId);
      if (!isCurrent() || mine !== loads) return;
      const result = take(plan, true); // 더 낮은 버전이어도 또 읽지 않는다
      if (result !== 'taken' && !(result === 'old' && state.plan)) error = REFUSED[result];
      else if (isReadError) set({ error: '' });
    } catch (caught) {
      if (!isCurrent() || mine !== loads) return;
      if (known === undefined || known === routePlanId) error = failureText(caught);
      lose(failureKind(caught), routePlanId);
    }
    set({ isLoading: false });
    if (error) report?.(error);
  }

  // 409에서 복귀할 때는 예전 경로 ID를 재사용하지 않는다.
  // 이 조회가 받아 화면에 넣은 경로만 돌려준다. 옛 조회가 됐거나 실패했으면 null이다. 화면에 다른 조회의 경로가 있어도 그것을 주지 않는다
  async function latest({ writeError = '', saved = false } = {}): Promise<Plan | null> {
    const explain = (message: string) => saved ? `저장했지만 최신 경로를 다시 불러오지 못했어요. ${message}` : message;
    byGroup = true;
    const isCurrent = scope.mark();
    const mine = ++loads;
    let taken: Plan | null = null;
    set({ plan: null, error: writeError, isLoading: true, canReload: true, canCreate: false });
    try {
      const plan = await api.latestPlan(groupId, me);
      if (!isCurrent() || mine !== loads) return null;
      const result = take(plan, true);
      if (result === 'taken') taken = plan;
      else setReadError(explain(REFUSED[result]));
    } catch (error) {
      if (!isCurrent() || mine !== loads) return null;
      const empty = !saved && statusOf(error) === 404 && codeOf(error) === 'ROUTE_PLAN_NOT_FOUND';
      known = undefined;
      isShut = !empty;
      if (isLost(failureKind(error))) scope.revoke();
      set({ canCreate: empty, error: empty ? '' : explain(failureText(error)) });
    }
    set({ isLoading: false });
    return taken;
  }

  // 다른 구성원의 확인은 경로 버전을 올리지 않는다. 상세를 읽은 뒤 확인 수와 편집 허용은 일행의 최신 경로에서 받는다
  async function readDetail(routePlanId: string): Promise<void> {
    const isCurrent = scope.mark();
    const mine = ++loads;
    set({ isLoading: true, error: '' });
    try {
      await api.readPlan(routePlanId, me, groupId);
      if (!isCurrent() || mine !== loads) return;
    } catch (error) {
      if (!isCurrent() || mine !== loads) return;
      const kind = failureKind(error);
      if (kind !== 'gone' && kind !== 'conflict') {
        setReadError(failureText(error));
        lose(kind, routePlanId);
        return set({ isLoading: false });
      }
    }
    await latest();
  }

  // 저장을 시작했거나 저장됐는지 모르는 동안에는 진행 중인 조회를 버리지 않는다. 그 조회가 권한을 잃었다고 알려 줄 수 있다
  async function write(input: unknown[], call: (key: string) => Promise<Plan>) {
    if (state.isSending) return; // 409 뒤 다시 읽는 동안도 막는다
    const target = known;
    set({ isSending: true, error: '' });
    const outcome = (await scope.send(input, call))();
    // 화면이 바뀌어 PATCH를 다시 보내지 않았으면 서버의 409처럼 새 화면을 다시 읽지 않는다
    if (outcome && (outcome.ok || codeOf(outcome.error) !== 'NOT_RESENT')) {
      set({ error: outcome.ok ? '' : failureText(outcome.error) }); // 다시 읽는 동안 화면을 떠나면 지워지도록 먼저 넣는다
      if (outcome.ok) {
        const result = take(outcome.value);
        if (byGroup && (result === 'taken' || result === 'old')) await latest({ saved: true });
        else if (result === 'taken') cancelReads(); // 저장한 경로를 받았으니 그 전에 시작한 조회는 옛 답이다
        else if (result === 'old') await refresh(known ?? outcome.value.routePlanId, setReadError);
        else set({ error: REFUSED[result] });
      } else {
        const kind = failureKind(outcome.error);
        if (kind === 'conflict' && byGroup) await latest({ writeError: failureText(outcome.error) });
        else if (kind === 'conflict' && known !== undefined) await refresh(known);
        lose(kind, kind === 'forbidden' ? known : target); // 저장할 권한이 없다면 그사이 받은 경로도 숨기고 다시 확인하게 한다
      }
    }
    set({ isSending: false });
  }

  return {
    // 따로 받은 답을 넣는다. 이미 본 것보다 옛 영수증이면 보던 경로를 두고 최신 경로를 한 번 다시 읽는다
    async receive(plan: Plan) {
      if (isShut) return;
      const result = take(plan);
      if (result === 'other') set({ error: REFUSED.other });
      if (result !== 'old') return;
      await refresh(known ?? plan.routePlanId, setReadError);
    },
    // 화면을 다시 열거나 조회가 시작되면 같은 경로와 버전이 남아 있어도 앞 화면의 편집은 끝난다.
    stopEditor(shown: PlanState, viewer: Viewer) {
      const { plan } = shown;
      if (!active || shown !== state || !plan || shown.isLoading || !canChangePlan(plan, viewer)) return null;
      const isSameVisit = scope.mark();
      const read = loads;
      const isCurrent = () => active && isSameVisit() && read === loads && state.plan === plan;
      const canUse = () => isCurrent() && !state.isLoading && !state.isSending;
      return {
        isCurrent,
        canUse,
        // 하차지 단위로 옮기므로 같은 곳에서 내리는 사람은 함께 움직인다
        async edit(order: string[]) {
          if (!canUse() || !plan.hasAllParticipants || !hasSameStops(order, plan)) return;
          const ids = order.flatMap((ref) => plan.stops.find((stop) => stop.ref === ref)!.participantIds);
          await write(['edit', plan.routePlanId, plan.version, ids], (key) =>
            api.editStops(plan.routePlanId, plan.version, ids, key, me, groupId, isCurrent));
        },
        async restore() {
          if (!canUse()) return;
          await write(['reset', plan.routePlanId, plan.version], (key) =>
            api.resetStops(plan.routePlanId, plan.version, key, me, groupId, isCurrent));
        },
      };
    },
    // 보고 있는 버전을 내가 확인했다고 남긴다. 확인 수를 아직 모르거나 이미 확인했으면 보내지 않는다
    async confirm() {
      const { plan } = state;
      if (!plan?.confirmation || plan.confirmation.mine || state.isLoading) return;
      await write(['confirm', plan.routePlanId, plan.version], (key) => api.confirmPlan(plan.routePlanId, plan.version, key, me, groupId));
    },
    enter() {
      const leave = scope.enter();
      active = true;
      isOpened = false;
      set({ isLoading: false, error: '' });
      return () => { active = false; leave(); };
    },
    async detail() {
      const { plan } = state;
      if (!active || !plan || state.isSending || state.isLoading) return;
      await readDetail(plan.routePlanId);
    },
    // 신청 전 확인 화면으로 넘어가기 직전 현재 일행에서 같은 경로를 보고 있는지 확인한다.
    // 이 확인이 보낸 조회의 답으로만 넘어간다. 기다리는 사이 다른 조회가 성공해 화면에 경로가 있어도 그것으로 넘어가지 않는다.
    // open이 false를 돌려주면 넘어가지 않은 것이라 다시 누를 수 있다
    async review(shown: Plan, open: (current: PlanState) => boolean | void) {
      if (!active || isOpened || state.isSending || state.isLoading || state.plan !== shown) return;
      const isCurrent = scope.mark();
      const fresh = await latest();
      if (!fresh || !isCurrent() || !active || isOpened) return;
      if (state.plan !== fresh || state.isLoading || state.isSending || state.error) return; // 답을 받은 직후 새 조회나 저장이 시작됐다
      if (fresh.groupId !== shown.groupId || fresh.routePlanId !== shown.routePlanId || fresh.version !== shown.version) return;
      isOpened = true;
      if (open(state) === false) isOpened = false;
    },
    // 일행으로 진입한 화면은 다시 들어와도 일행의 현재 경로를 읽는다.
    async load(routePlanId?: string): Promise<void> {
      const target = known ?? routePlanId;
      if (!target || (byGroup && !routePlanId)) {
        await latest();
        return;
      }
      set({ error: '' });
      await refresh(target, setReadError);
    },
    create: (detourLimitMinutes: number) =>
      write(['create', groupId, detourLimitMinutes], (key) => api.createPlan(groupId, detourLimitMinutes, key, me)),
  };
}
