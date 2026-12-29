// 명세 초안에 맞춘 것이라 아직 실제 서버에 연결하지 않는다. 연결할 때 createPartyApi(api.request)를 만들어 화면에 넘긴다.
// 초안 형식은 이 파일의 to... 함수에서만 읽는다. services/party의 내부 결과(version 등)는 초안과 달라 받지 않는다.
// 대표인지, 내가 누구인지, 신청 전인지는 초안 응답에 없어 화면 인자로 받는다. 빠진 값은 0으로 채우지 않고 null로 둔다.

export type Request = <T>(method: 'GET' | 'POST' | 'PATCH', path: string, options?: { body?: unknown; idempotencyKey?: string }) => Promise<T>;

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

// 다른 사람의 하차지가 넘어가지 않게 dropoff는 읽지 않는다. role은 값 목록을 확인하지 못해 읽지 않는다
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

export type PartyApi = ReturnType<typeof createPartyApi>;

export function createPartyApi(request: Request) {
  const id = encodeURIComponent;
  return {
    // 링크 초대만 만든다. 서버도 앱도 상대에게 보내지 않는다
    async invite(groupId: string, idempotencyKey: string) {
      const body = { channel: 'LINK', phone: null };
      return toInvitation(await request<Raw>('POST', `/customer/groups/${id(groupId)}/invitations`, { body, idempotencyKey }), groupId);
    },
    members: async (groupId: string) => toGroup(await request<Raw>('GET', `/customer/groups/${id(groupId)}/members`), groupId),
    async respond(invitationId: string, body: ResponseBody, idempotencyKey: string): Promise<Decision> {
      const raw = await request<Raw>('POST', `/customer/invitations/${id(invitationId)}/responses`, { body, idempotencyKey });
      if (raw?.invite_status !== body.decision || isOther(raw.invitation_id, invitationId)) throw unreadable('응답이 저장됐는지 확인하지 못했어요. 다시 시도해 주세요.');
      return body.decision;
    },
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

type Outcome<T> = { ok: true; value: T } | { ok: false; error: unknown };

// 한 화면의 요청을 관리한다. 저장은 한 번에 하나만 보내고, 화면을 떠나거나 대상이 바뀌거나 권한을 잃은 뒤에 온 답은 버린다.
// 답을 화면에 전하지 못한 요청의 키는 남겨 두어, 같은 내용을 다시 보내면 서버가 처음 결과를 준다.
function createScope(newKey: () => string) {
  const keys = new Map<string, string>();
  let turn = 0;
  let busy = false;
  const mark = () => {
    const mine = turn;
    return () => turn === mine;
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

export type ResponseState = { result: Decision | null; isClosed: boolean; isSending: boolean; error: string };
export const EMPTY_RESPONSE: ResponseState = { result: null, isClosed: false, isSending: false, error: '' };

const CLOSED = ['INVITATION_EXPIRED', 'INVITATION_ALREADY_RESPONDED', 'GROUP_ALREADY_REQUESTED'];

export function createResponseSession(api: PartyApi, newKey: () => string, show: (state: ResponseState) => void) {
  const scope = createScope(newKey);
  let state = EMPTY_RESPONSE;
  const set = (change: Partial<ResponseState>) => show((state = { ...state, ...change }));
  return {
    // 화면에 들어올 때와 초대 번호를 바꿀 때 부른다. 이미 받은 결과는 다시 들어와도 그대로 보여 준다
    enter() {
      const leave = scope.enter();
      set({ isClosed: false, isSending: scope.isBusy(), error: '' });
      return leave;
    },
    async respond(invitationId: string, body: ResponseBody) {
      if (scope.isBusy()) return;
      set({ isSending: true, error: '' });
      const outcome = (await scope.send(['respond', invitationId, body], (key) => api.respond(invitationId, body, key)))();
      set({ isSending: false });
      if (outcome?.ok) set({ result: outcome.value });
      else if (outcome) {
        const isClosed = failureKind(outcome.error) === 'gone' || CLOSED.includes(codeOf(outcome.error));
        set({ isClosed, error: failureText(outcome.error) });
      }
    },
  };
}
