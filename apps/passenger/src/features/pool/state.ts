import type { Dispatch, LimitChanges, LimitName, Limits, Matching, Proposal, Stop } from './api';

export const OPTIONS: Record<LimitName, number[]> = {
  walk_limit_minutes: [3, 5, 7, 8, 10],
  wait_limit_minutes: [5, 10, 15, 20],
  detour_limit_minutes: [3, 6, 10],
  max_size: [2, 3],
};
export const LIMITS = Object.keys(OPTIONS) as LimitName[];

export type Entry = { callId: string; proposalId: string };
export type Confirmed = { proposal: Proposal; dispatch: Dispatch; isMatched: boolean };
export type Failed = { message: string; isFinal: boolean };
export type Phase =
  | 'mismatch' | 'respond' | 'member' | 'waiting' | 'overdue' | 'searching' | 'assigned' | 'expired' | 'declined' | 'canceled' | 'closed' | 'ended' | 'checking';

const statusOf = (e: unknown) => (e instanceof Error && 'status' in e ? Number(e.status) : 0);

// 서버가 처리하지 않겠다고 답한 것. 연결이 끊기거나 서버가 아프면 처리됐는지 알 수 없다
export function isRefused(e: unknown): boolean {
  const status = statusOf(e);
  return status >= 400 && status < 500 && status !== 408 && status !== 429;
}

// 볼 권한부터 사라졌을 수 있는 거절. 앞서 받은 내용도 더 보여 주지 않는다
export const isDenied = (e: unknown): boolean => [401, 403, 404].includes(statusOf(e));

// 서버의 상태가 화면과 달라졌을 수 있는 실패. 형식이 잘못된 요청은 아무것도 바꾸지 않았다
export const isUnsure = (e: unknown): boolean => ![400, 422].includes(statusOf(e));

export const failureOf = (e: unknown): Failed => ({
  message: e instanceof Error && 'status' in e ? e.message : '잠시 후 다시 시도해 주세요.',
  isFinal: isRefused(e),
});

// 토큰은 갱신할 때마다 바뀌지만 sid는 로그인할 때만 바뀐다
export function sessionKey(accessToken: string): string {
  try {
    const { sid } = JSON.parse(atob(accessToken.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')));
    return typeof sid === 'string' && sid ? sid : accessToken;
  } catch {
    return accessToken;
  }
}

export function createPendingKey(newKey: () => string) {
  let pending: { request: string; key: string } | null = null;
  let followed: string | null = null;
  return {
    keyFor(value: unknown): string {
      const request = JSON.stringify(value);
      if (pending?.request !== request) pending = { request, key: newKey() };
      return pending.key;
    },
    // 편집값이 그대로일 때만 같은 요청의 재시도다. 사용자가 고쳤거나 조회한 저장값이 따라잡아 편집값이 달라졌으면 다음 저장은 새 요청이다
    follow(draft: LimitChanges): void {
      const next = JSON.stringify(LIMITS.map((name) => draft[name] ?? null));
      if (next !== followed) pending = null;
      followed = next;
    },
    settle: () => void (pending = null),
  };
}

// 마지막에 시작한 조회만 화면에 쓴다. 밀려난 조회를 기다리던 쪽도 마지막 조회가 끝나야 풀린다
export function createLatest() {
  let turn = 0;
  let last: Promise<void> = Promise.resolve();
  return (work: (isLatest: () => boolean) => Promise<void>): Promise<void> => {
    const mine = ++turn;
    const isLatest = () => mine === turn;
    last = work(isLatest).then(() => (isLatest() ? undefined : last));
    return last;
  };
}

export const secondsSince = (at: number, now: number) => Math.max(0, Math.floor((now - at) / 1000));
export const secondsLeft = (seconds: number | null, passed: number) => (seconds === null ? null : Math.max(0, seconds - passed));
export const isWaitOpen = (minutes: number, elapsedSeconds: number) => minutes * 60 > elapsedSeconds;

export function changedFields(saved: Limits, draft: LimitChanges): LimitChanges {
  return Object.fromEntries(LIMITS.filter((name) => draft[name] !== undefined && draft[name] !== saved[name]).map((name) => [name, draft[name]]));
}

// 저장값과 같은 값을 고르면 편집값에서 뺀다. 남겨 두면 저장값이 바뀐 뒤 고치지 않은 값이 변경으로 되살아난다
export const chooseLimit = (saved: Limits, draft: LimitChanges, name: LimitName, value: number): LimitChanges =>
  changedFields(saved, { ...draft, [name]: value });

// 이 앱은 중형 동성 조건만 고친다. 다른 조건이면 보여 주기만 한다
export const isSupported = (p: Pick<Matching['preferences'], 'taxi_type' | 'gender_rule'>) => p.taxi_type === 'MEDIUM' && p.gender_rule === 'SAME_GENDER';

export function canEditMatching(m: Matching, callId: string, passed: number): boolean {
  return (
    m.call_id === callId && m.is_representative && m.call_status === 'REQUESTED' && m.matching_status === 'SEARCHING' && isSupported(m.preferences) &&
    Number.isInteger(m.state_version) && m.state_version >= 0 && (!m.proposal || m.proposal.status === 'CLOSED') &&
    m.wait_limit_at !== null && (secondsLeft(m.remaining_seconds, passed) ?? 0) > 0
  );
}

export function matchingChanges(m: Matching, callId: string, draft: LimitChanges, passed: number): LimitChanges | null {
  if (!canEditMatching(m, callId, passed)) return null;
  const changes = changedFields(m.preferences, draft);
  if (changes.wait_limit_minutes !== undefined && !isWaitOpen(changes.wait_limit_minutes, m.elapsed_seconds + passed)) return null;
  return Object.keys(changes).length ? changes : null;
}

// 주소의 ID는 배열이나 엉뚱한 글자로도 온다. 경로를 바꿀 수 있는 값은 조회하기 전에 막는다
export const routeId = (value: unknown): string | null => (typeof value === 'string' && /^[A-Za-z0-9_-]+$/.test(value) ? value : null);

const isVersion = (value: unknown): value is number => Number.isInteger(value) && Number(value) >= 0;

type Versioned = { call_id: string; state_version: number };
export type Accept = (...seen: Versioned[]) => boolean;

// 로그인과 호출마다 본 가장 높은 번호를 기억하고, 모두 그 번호일 때만 받는다. 다른 호출의 응답은 기억하지 않는다
export function createVersions() {
  const highest = new Map<string, number>();
  return (session: string, callId: string): Accept =>
    (...seen) => {
      const key = JSON.stringify([session, callId]);
      const mine = seen.filter((one) => one.call_id === callId && isVersion(one.state_version)).map((one) => one.state_version);
      const top = Math.max(highest.get(key) ?? 0, ...mine);
      highest.set(key, top);
      return mine.length === seen.length && mine.every((version) => version === top);
    };
}

export type Turn = { isCurrent: () => boolean; discard: () => void };
export type Seen<T> = { value: T; at: number; receivedAt: number };
export type Live<T> = { seen: Seen<T> | null; failure: Failed | null; busy: boolean };

// at은 조회를 시작한 때다. 답이 늦게 와도 남은 시간을 길게 보여 주지 않는다. receivedAt은 답을 받은 때로, 마감 뒤 조회가 이르지 않게 한다
export function createLive<T>(isActive: () => boolean, show: (change: Partial<Live<T>>) => void, isDroppedOnFailure = false) {
  const inOrder = createLatest();
  let fresh: Seen<T> | null = null;
  let loading = false;
  return {
    isActive,
    // 버튼이 다시 그려지기 전에 한 번 더 눌린 것을 가린다
    isLoading: () => loading,
    load(read: (turn: Turn) => Promise<T>): Promise<void> {
      if (!isActive()) return Promise.resolve();
      return inOrder(async (isLatest) => {
        const isCurrent = () => isLatest() && isActive();
        const at = Date.now();
        fresh = null;
        loading = true;
        show({ busy: true });
        try {
          const value = await read({ isCurrent, discard: () => void (isCurrent() && show({ seen: null })) });
          if (!isCurrent()) return;
          loading = false;
          fresh = { value, at, receivedAt: Date.now() };
          show({ seen: fresh, failure: null, busy: false });
        } catch (e) {
          if (!isCurrent()) return;
          loading = false;
          const failure = failureOf(e);
          show({ failure, busy: false, ...(isDroppedOnFailure || failure.isFinal ? { seen: null } : {}) });
        }
      });
    },
    // 쓰기는 이 값으로만 한다. 조회 중이거나 조회에 실패했거나 떠난 화면이면 null이다
    current: (): Seen<T> | null => (isActive() ? fresh : null),
    // 권한이 거절되면 다시 조회하기 전에 부른다. 떠난 화면이어도 버린다. 진행 중이던 조회는 뒤이은 load가 밀어낸다
    drop(): void {
      fresh = null;
      show({ seen: null, failure: null });
    },
  };
}

// 공용 진입에 다시 확인하라고 알린다. 떠난 화면이면 알리지 않고, 받는 쪽이 실패해도 이미 끝난 쓰기에 영향을 주지 않는다
export const createNotify = (isActive: () => boolean, onChange: () => unknown) => (): void => {
  if (isActive()) void (async () => onChange())().catch(() => {});
};

export type Deadline = { key: string; at: number };

// 서버는 시각의 소수점을 버린다. 표시된 초가 다 지나야 서버에서도 마감이 지난다
const stageDeadline = (p: Pick<Proposal, 'proposal_id' | 'status' | 'expires_at'>): Deadline => ({
  key: JSON.stringify([p.proposal_id, p.status, p.expires_at]),
  at: Date.parse(p.expires_at) + 1000,
});

export const ongoingProposal = (m: Matching) => (m.proposal && ['HELD', 'REP_PENDING', 'DRIVER_PENDING'].includes(m.proposal.status) ? m.proposal : null);

// 화면에 알릴 상태. 호출이 끝났는지부터 본다. 서버는 끝난 호출이나 임시 확보인 호출에도 MATCHED를 보낸다
export function matchingStatusOf(m: Matching): string {
  if (m.call_status === 'COMPLETED') return 'COMPLETED';
  if (m.matching_status === 'WAIT_EXPIRED' && m.call_status !== 'CANCELED') return 'WAIT_EXPIRED';
  if (ENDED_CALLS.includes(m.call_status)) return 'ENDED';
  if (m.call_status !== 'PROVISIONAL' || m.matching_status !== 'MATCHED') return m.matching_status;
  return m.proposal?.status === 'DRIVER_PENDING' ? 'DISPATCHING' : 'PROVISIONAL';
}

export const isMatchingOver = (m: Matching): boolean => ['COMPLETED', 'WAIT_EXPIRED', 'ENDED'].includes(matchingStatusOf(m));

export function matchingDeadline({ value: m, receivedAt }: Seen<Matching>): Deadline | null {
  if (isMatchingOver(m)) return null;
  const proposal = ongoingProposal(m);
  if (proposal) return stageDeadline(proposal);
  if (m.matching_status !== 'SEARCHING' || m.wait_limit_at === null || m.remaining_seconds === null) return null;
  return { key: m.wait_limit_at, at: receivedAt + (m.remaining_seconds + 1) * 1000 };
}

export const proposalDeadline = ({ proposal: p, isMatched }: Confirmed): Deadline | null =>
  isMatched && ['REP_PENDING', 'DRIVER_PENDING'].includes(p.status) ? stageDeadline(p) : null;

// scope(로그인, 호출)와 단계, 마감마다 한 번만 참이다. 서버가 아직 끝나지 않았다고 답해도 되풀이하지 않는다
export function createOnce() {
  const done = new Set<string>();
  return (deadline: Deadline | null, now: number, ...scope: string[]): boolean => {
    if (!deadline || !(now >= deadline.at)) return false;
    const key = JSON.stringify([...scope, deadline.key]);
    if (done.has(key)) return false;
    done.add(key);
    return true;
  };
}

export function isSameProposal({ callId, proposalId }: Entry, p: Proposal, d: Dispatch): boolean {
  const summary = d.proposal;
  return (
    p.call_id === callId && d.call_id === callId && p.proposal_id === proposalId && summary?.proposal_id === proposalId && isVersion(p.state_version) &&
    p.state_version === d.state_version && p.status === summary.status && p.decision === summary.decision && p.expires_at === summary.expires_at
  );
}

// 맞지 않으면 버리고 한 번만 다시 읽는다. 그 사이 화면이나 로그인이 바뀌었으면 다시 읽지 않는다
async function readTwice<T>(read: () => Promise<T>, isRight: (value: T) => boolean, { isCurrent, discard }: Turn) {
  for (let retries = 1; ; retries--) {
    const value = await read();
    const isMatched = isRight(value);
    if (isMatched) return { value, isMatched };
    discard();
    if (retries === 0 || !isCurrent()) return { value, isMatched };
  }
}

// 답이 오는 대로 번호를 기억한다. 짝이 늦거나 실패해도, 밀려난 조회여도 본 번호는 남아 낡은 제안에 답하지 않게 한다. 보여 줄지는 readConfirmed가 정한다
export function readBoth(accept: Accept, proposal: Promise<Proposal>, dispatch: Promise<Dispatch>): Promise<[Proposal, Dispatch]> {
  const observe = async <T extends Versioned>(reading: Promise<T>): Promise<T> => {
    const value = await reading;
    accept(value);
    return value;
  };
  return Promise.all([observe(proposal), observe(dispatch)]);
}

export async function readConfirmed(read: () => Promise<[Proposal, Dispatch]>, entry: Entry, accept: Accept, turn: Turn): Promise<Confirmed> {
  const { value, isMatched } = await readTwice(read, ([p, d]) => accept(p, d) && isAgreed(entry, p, d), turn);
  return { proposal: value[0], dispatch: value[1], isMatched };
}

export async function readLatestMatching(read: () => Promise<Matching>, accept: Accept, turn: Turn): Promise<Matching> {
  const { value, isMatched } = await readTwice(read, (matching) => accept(matching), turn);
  if (!isMatched) throw new Error('최신 매칭 상태가 아니다');
  return value;
}

const OPEN_CALLS = ['REQUESTED', 'PROVISIONAL'];
const ENDED_CALLS = ['CANCELED', 'UNMATCHED', 'NO_SHOW', 'COMPLETED'];

// 제안, 배차, 호출의 상태가 함께 나올 수 있는 조합인지 본다. 모르는 상태도 맞지 않는 것으로 본다
function isPossible(entry: Entry, p: Proposal, d: Dispatch): boolean {
  switch (p.status) {
    case 'HELD':
      return d.dispatch_status === 'SEARCHING' && OPEN_CALLS.includes(d.call_status);
    case 'REP_PENDING': // 임시 확보한 호출은 PROVISIONAL이다. 답할 수 있는지는 서버가 점유를 확인해 is_response_required로 알린다
      return d.dispatch_status === 'WAITING_REPRESENTATIVES' && OPEN_CALLS.includes(d.call_status) && p.decision !== 'DECLINED';
    case 'DRIVER_PENDING':
      return d.dispatch_status === 'WAITING_DRIVER' && OPEN_CALLS.includes(d.call_status) && p.decision === 'ACCEPTED';
    case 'CLOSED':
      return ['SEARCHING', 'ENDED'].includes(d.dispatch_status);
    case 'CONFIRMED':
      if (d.dispatch_status === 'ENDED') return ENDED_CALLS.includes(d.call_status);
      return isAssigned(entry, p, d) || (d.dispatch_status === 'CONFIRMING' && !ENDED_CALLS.includes(d.call_status));
    default:
      return false;
  }
}

export const isAgreed = (entry: Entry, p: Proposal, d: Dispatch): boolean => isSameProposal(entry, p, d) && isPossible(entry, p, d);

export function canRespond(entry: Entry, p: Proposal, d: Dispatch, now: number): boolean {
  return (
    isAgreed(entry, p, d) && p.status === 'REP_PENDING' && p.is_representative === true && p.is_response_required === true && p.decision === null &&
    Number.isInteger(p.version) && p.version > 0 && now < Date.parse(p.expires_at)
  );
}

// 답을 보내기 직전에 본다. shown은 누른 버튼과 함께 보여 준 자료, fresh는 지금 쓸 수 있는 자료다. 둘이 다르면 사용자가 보지 않은 제안이라 보내지 않는다
// 다른 화면이 더 높은 번호를 보았으면 보여 준 제안이 낡은 것이라 다시 조회한다
export function checkAnswer(entry: Entry, shown: Seen<Confirmed> | null, fresh: Seen<Confirmed> | null, accept: Accept, now: number): 'send' | 'reload' | null {
  if (!shown || shown !== fresh) return null;
  const { proposal, dispatch, isMatched } = shown.value;
  if (!isMatched || !canRespond(entry, proposal, dispatch, now)) return null;
  return accept(proposal, dispatch) ? 'send' : 'reload';
}

export function isAssigned(entry: Entry, p: Proposal, d: Dispatch): boolean {
  return (
    isSameProposal(entry, p, d) && d.dispatch_status === 'ASSIGNED' && ['CONFIRMED', 'BOARDED'].includes(d.call_status) &&
    p.status === 'CONFIRMED' && p.decision !== 'DECLINED' && !!d.trip?.trip_id?.trim() && ['ASSIGNED', 'IN_PROGRESS'].includes(d.trip.status)
  );
}

const CLOSED: Record<string, Phase> = { REP_REJECTED: 'declined', REP_TIMEOUT: 'expired', CALL_CANCELED: 'canceled' };

export function phaseOf({ proposal: p, dispatch: d, isMatched }: Confirmed, entry: Entry, now: number): Phase {
  if (!isMatched) return 'mismatch';
  if (p.status === 'CLOSED') return CLOSED[p.close_reason ?? ''] ?? 'closed';
  if (d.dispatch_status === 'ENDED') return 'ended';
  if (isAssigned(entry, p, d)) return 'assigned';
  if (p.status === 'DRIVER_PENDING') return 'searching';
  if (p.status !== 'REP_PENDING') return 'checking';
  // 답만 막는다. 만료됐는지는 서버가 정한다
  if (!(now < Date.parse(p.expires_at))) return 'overdue';
  if (p.decision === 'ACCEPTED') return 'waiting';
  if (canRespond(entry, p, d, now)) return 'respond';
  return p.is_representative ? 'checking' : 'member';
}

export const isOngoing = ({ proposal: p, dispatch: d, isMatched }: Confirmed, entry: Entry) =>
  isMatched && p.status !== 'CLOSED' && d.dispatch_status !== 'ENDED' && !isAssigned(entry, p, d);

export const won = (amount: number) => `${amount.toLocaleString('ko-KR')}원`;
export const savingText = (solo: number, pooled: number) => (solo > pooled ? won(solo - pooled) : '없음');
export const minutesText = (seconds: number | null) => (seconds === null ? '계산 중' : seconds <= 0 ? '0초' : `약 ${Math.ceil(seconds / 60)}분`);
export const timeText = (iso: string) => new Date(iso).toLocaleTimeString('ko-KR', { hour: 'numeric', minute: '2-digit' });

export function dropoffText(stops: Stop[]): string {
  const mine = [...stops].sort((a, b) => a.sequence - b.sequence).flatMap((stop, i) => (stop.is_mine ? [`${i + 1}번째`] : []));
  return mine.length ? `${stops.length}곳 중 ${mine.join(', ')}` : '계산 중';
}
