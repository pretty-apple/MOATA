export type Place = { name: string | null; address: string | null; lat: number; lng: number };

type Call = {
  call_id: string;
  mode: 'SOLO' | 'PARTY_ONLY' | 'EXTERNAL_POOL';
  status: string;
  origin: Place | null;
  destination: Place | null;
  headcount: number;
  requested_at: string;
  wait_limit_at: string | null;
  state_version: number;
};

export type CallDetail = Call & {
  condition: {
    taxi_type: string;
    gender_rule: string | null;
    walk_limit_minutes: number | null;
    wait_limit_minutes: number | null;
    detour_limit_minutes: number | null;
    max_size: number | null;
  } | null;
  agreed_cap_krw: number | null;
  trip_id: string | null;
  end_reason: string | null;
};

export type Current = {
  call: Call;
  active_proposal: { proposal_id: string; status: string; expires_at: string; decision: string | null } | null;
  trip: { trip_id: string; status: string } | null;
  my_ride: { participant_id: string; status: string } | null;
  server_time: string;
};

export type View =
  | { stage: 'IDLE' } // 로그인 전이거나 아직 아무것도 열지 않았다
  | { stage: 'INVALID' } // 호출 ID로 쓸 수 없는 값
  | { stage: 'NONE' } // 진행 중인 호출이 없다
  | { stage: 'LOADING'; callId: string | null }
  | { stage: 'SEARCHING'; callId: string } // P18
  | { stage: 'PROPOSAL'; callId: string; proposalId: string; expiresAt: string } // P08
  | { stage: 'WAITING'; callId: string } // 아직 배정되지 않았다
  | { stage: 'PICKUP' | 'RIDING'; callId: string; tripId: string }
  | { stage: 'LEFT'; callId: string; status: string } // 일행은 남았지만 나는 내렸거나 타지 않았다
  | { stage: 'ENDED'; callId: string; status: string; reason: string | null }
  | { stage: 'RECHECK'; callId: string | null } // 답이 서로 어긋난다. refresh로 다시 확인한다
  | { stage: 'FAILED'; callId: string | null; checkedAt: number | null } // refresh로 다시 시도한다
  | { stage: 'UNAVAILABLE'; code: string }; // 볼 권한이 없거나 없는 호출

export type State = { view: View; detail: CallDetail | null; isLoading: boolean };

type Request = <T>(method: 'GET', path: string) => Promise<T>;

const CURRENT = '/customer/calls/current';
const ENDED = ['COMPLETED', 'CANCELED', 'UNMATCHED', 'NO_SHOW'];
const ACTIVE = ['REQUESTED', 'PROVISIONAL', 'CONFIRMED', 'BOARDED'];
const NOT_YET_ON = ['WAITING', 'CHECKED_IN', 'PIN_VERIFIED', 'RECHECK'];
const GOT_OFF = ['ALIGHTED', 'NO_SHOW'];
const REFUSED = [400, 401, 403, 404];
const IDLE: State = { view: { stage: 'IDLE' }, detail: null, isLoading: false };

const isVersion = (value: unknown) => Number.isSafeInteger(value) && (value as number) >= 0;
const readTime = (value: unknown) => (typeof value === 'string' ? Date.parse(value) : NaN);

/** 서버는 %2F를 풀어서 주소를 고르므로, 다른 주소가 될 수 있는 ID는 인코딩하지 않고 거절한다. */
export function detailPath(callId: string): string | null {
  if (!callId.trim() || ['current', '.', '..'].includes(callId) || /[/\\\u0000-\u001f]/.test(callId)) return null;
  try {
    return `/customer/calls/${encodeURIComponent(callId)}`;
  } catch {
    return null; // 짝이 맞지 않는 유니코드
  }
}

/**
 * 같은 호출의 상세와 current로 열 화면을 고른다. 조금이라도 어긋나면 짐작하지 않고 RECHECK다.
 * latest는 지금까지 본 가장 늦은 서버 시각이다. 과거 시각의 답이 와도 이미 만료된 제안을 다시 열지 않는다.
 */
export function decide(detail: CallDetail, current: Current | null, latest = -Infinity): View {
  const { call_id: callId, status } = detail;
  const recheck: View = { stage: 'RECHECK', callId };
  const mine = current?.call?.call_id === callId ? current : null;
  if (mine && mine.call.mode !== detail.mode) return recheck;
  if (ENDED.includes(status)) {
    return mine && mine.call.state_version > detail.state_version ? recheck : { stage: 'ENDED', callId, status, reason: detail.end_reason };
  }
  if (!ACTIVE.includes(status) || !mine || mine.call.status !== status || mine.call.state_version !== detail.state_version) return recheck;

  if (status === 'REQUESTED' || status === 'PROVISIONAL') {
    const offer = mine.active_proposal;
    if (detail.mode !== 'EXTERNAL_POOL') return { stage: 'WAITING', callId };
    // 휴대폰 시계는 틀릴 수 있어 서버 시각과 비교한다
    if (offer?.proposal_id && offer.status === 'REP_PENDING' && Date.parse(offer.expires_at) > Math.max(latest, readTime(mine.server_time))) {
      return { stage: 'PROPOSAL', callId, proposalId: offer.proposal_id, expiresAt: offer.expires_at };
    }
    return { stage: status === 'REQUESTED' ? 'SEARCHING' : 'WAITING', callId };
  }

  const trip = mine.trip;
  const ride = mine.my_ride?.status;
  if (!detail.trip_id || trip?.trip_id !== detail.trip_id || !ride || !['ASSIGNED', 'IN_PROGRESS'].includes(trip.status)) return recheck;
  if (GOT_OFF.includes(ride)) return { stage: 'LEFT', callId, status: ride };
  if (ride === 'BOARDED' && status === 'BOARDED') return { stage: 'RIDING', callId, tripId: trip.trip_id };
  // 일행이 먼저 타서 호출이 BOARDED여도 나는 아직 승차 대기다
  if (NOT_YET_ON.includes(ride) && trip.status === 'ASSIGNED') return { stage: 'PICKUP', callId, tripId: trip.trip_id };
  return recheck;
}

const isOver = (view: View) => view.stage === 'ENDED' || view.stage === 'LEFT';

/** 서로 맞지만 seen보다 낮은 답(older)이 왔을 때 보던 화면을 그대로 둬도 되는지 본다. */
function canKeep({ view, detail }: State, callId: string, older: View, current: Current | null, seen: number, latest: number): boolean {
  if (view.stage === 'LOADING' || !('callId' in view) || view.callId !== callId) return false;
  if (!detail) return true; // FAILED와 RECHECK에는 되돌아갈 정보가 없다
  if (detail.state_version < seen) return false; // 보던 화면도 이미 옛것이다
  if (isOver(older) && !isOver(view)) return false; // 끝난 호출이 다시 진행될 수는 없다
  return view.stage !== 'PROPOSAL' || (current !== null && Date.parse(view.expiresAt) > Math.max(latest, readTime(current.server_time)));
}

/**
 * 앱을 다시 열거나 다시 연결됐을 때 어느 호출의 어느 화면으로 갈지 정한다. 메모리에만 두고 저장하지 않는다.
 * request에는 승객 앱의 api.request를 넣는다. 로그인이 바뀌면 다른 함수보다 먼저 setSession을 부른다.
 */
export function createRecovery({ request, now = Date.now }: { request: Request; now?: () => number }) {
  let state = IDLE;
  let session: string | null = null;
  let target: string | null | undefined; // 명시한 호출 ID. null이면 자동 복원, undefined면 연 것이 없다
  let order = 0; // 마지막 조회의 번호. 이보다 앞선 조회의 답은 성공이든 오류든 버린다
  let running: Promise<void> = Promise.resolve();
  let active: string | null = null; // current가 마지막으로 알려 준 진행 중인 호출. 자동 복원이 실패했을 때만 보인다
  let latest = -Infinity; // 마지막 current 수신 시점의 서버 시각 하한
  let receivedAt = 0;
  const serverNow = () => latest + (performance.now() - receivedAt);
  const expired = (view: View) => view.stage === 'PROPOSAL' && Date.parse(view.expiresAt) <= serverNow();
  const highest = new Map<string, number>(); // 호출마다 본 가장 높은 state_version. 화면이 실패로 바뀌어도 남긴다
  const checkedAt = new Map<string | null, number>(); // 마지막으로 확인한 시각. null은 진행 중인 호출이 없다고 확인한 때다
  const listeners = new Set<() => void>();

  const notify = () => [...listeners].forEach((listener) => listener());

  function settle(view: View, detail: CallDetail | null = null) {
    state = { view, detail, isLoading: false };
    notify();
  }

  /** 답을 받는 즉시 부른다. 이어지는 답이 실패하거나 어긋나도 본 번호를 잊지 않는다. 쓸 수 없거나 옛 답이면 false다. */
  function remember(call: Call | null | undefined): boolean {
    if (typeof call?.call_id !== 'string' || !detailPath(call.call_id) || !isVersion(call.state_version)) return false;
    const seen = highest.get(call.call_id) ?? 0;
    highest.set(call.call_id, Math.max(seen, call.state_version));
    return call.state_version >= seen;
  }

  /** 명시한 호출과 다른 호출이어도 그 호출의 번호로 기억한다. 열어 둔 대상은 바꾸지 않는다. 채택하지 않은 답이면 false다. */
  function rememberCurrent(current: Current | null): boolean {
    if (current === null) active = null;
    else if (remember(current?.call)) {
      const isActive = ACTIVE.includes(current.call.status) && !GOT_OFF.includes(current.my_ride?.status ?? '');
      active = isActive ? current.call.call_id : null;
    } else return false;
    return true;
  }

  /** 번호가 낮은 답이어도 서버 시각은 믿을 수 있어 따로 기억한다. 읽을 수 없는 시각은 버린다. */
  function rememberTime(current: Current | null) {
    const time = readTime(current?.server_time);
    if (!Number.isFinite(time)) return;
    // 단말 시계 변경과 과거 응답이 제안 기한을 연장하지 않도록 수신 후 경과 시간만 더한다.
    const at = performance.now();
    latest = Math.max(time, latest + (at - receivedAt));
    receivedAt = at;
  }

  function clearWhileLoading(callId: string | null) {
    state = { view: { stage: 'LOADING', callId }, detail: null, isLoading: true };
    notify();
  }

  /**
   * 자동 복원에서 보던 화면이 무효가 되면 상세를 기다리지 않고 지운다. 조회가 교체돼도 옛 화면으로 돌아가지 않는다.
   * 제안은 서버 시각으로, 실패 화면은 진행 중인 호출로 보고, 나머지는 채택한 current와만 견준다.
   */
  function dropOutdated(current: Current | null, isAdopted: boolean) {
    const { view, detail } = state;
    const isInactive = view.stage === 'FAILED' && view.callId !== active;
    const isChanged = isAdopted && detail !== null
      && (detail.call_id !== current?.call.call_id || JSON.stringify(decide(detail, current, latest)) !== JSON.stringify(view));
    if (expired(view) || isInactive || isChanged) clearWhileLoading(null);
  }

  /** seen은 이번 조회 전까지 본 가장 높은 번호다. */
  function accept(callId: string, detail: CallDetail | null, current: Current | null, seen: number) {
    if (detail?.call_id !== callId) return settle({ stage: 'RECHECK', callId });
    const versions = [detail.state_version, ...(current?.call?.call_id === callId ? [current.call.state_version] : [])];
    if (!versions.every(isVersion)) return settle({ stage: 'RECHECK', callId });
    const view = decide(detail, current, latest);
    if (view.stage === 'RECHECK') return settle(view);
    if (Math.max(...versions) < seen) {
      return canKeep(state, callId, view, current, seen, serverNow()) ? settle(state.view, state.detail) : settle({ stage: 'RECHECK', callId });
    }
    if (expired(view)) return settle({ stage: 'RECHECK', callId });
    if (view.stage === 'ENDED' && active === callId) active = null;
    checkedAt.set(callId, now());
    settle(view, detail);
  }

  /** callId는 실제로 조회한 호출이고, failedId는 통신 실패 화면에 남길 호출이다. */
  function reject(callId: string | null, error: unknown, failedId: string | null) {
    const { status, code } = (error ?? {}) as { status?: number; code?: string };
    if (status !== undefined && REFUSED.includes(status)) {
      checkedAt.delete(callId);
      if (status === 401 || callId === active) active = null;
      return settle({ stage: 'UNAVAILABLE', code: code ?? 'UNKNOWN' });
    }
    settle({ stage: 'FAILED', callId: failedId, checkedAt: checkedAt.get(failedId) ?? null });
  }

  async function check(wanted: string | null, mine: number) {
    let callId = wanted ?? active;
    let failedId = callId;
    try {
      let current: Current | null = null;
      if (wanted === null) {
        current = await request<Current | null>('GET', CURRENT);
        if (mine !== order) return;
        if (current === null) {
          active = null;
          checkedAt.set(null, now());
          return settle({ stage: 'NONE' });
        }
        rememberTime(current);
        callId = current?.call?.call_id ?? null;
      }
      const path = callId && detailPath(callId);
      if (!callId || !path) return settle({ stage: 'RECHECK', callId });
      const seen = highest.get(callId) ?? 0;
      if (wanted === null) {
        const isAdopted = rememberCurrent(current);
        failedId = active; // 옛 current가 가리켰거나 내가 이미 내린 호출은 실패 화면에 남기지 않는다
        dropOutdated(current, isAdopted);
        if (mine !== order) return; // 알림을 받은 쪽이 다시 조회했거나 로그인을 바꿨다
      }
      const detail = await request<CallDetail | null>('GET', path);
      if (mine !== order) return;
      if (detail?.call_id === callId) remember(detail);
      if (wanted !== null && detail?.call_id === wanted && ACTIVE.includes(detail.status)) {
        const previous = state.detail;
        const changed = previous && detail.state_version >= previous.state_version
          && (detail.state_version !== previous.state_version || detail.status !== previous.status
            || detail.mode !== previous.mode || detail.trip_id !== previous.trip_id);
        if (changed || expired(state.view)) clearWhileLoading(wanted);
        if (mine !== order) return;
        current = await request<Current | null>('GET', CURRENT);
        if (mine !== order) return;
        rememberTime(current);
        rememberCurrent(current);
      }
      accept(callId, detail, current, seen);
    } catch (error) {
      if (mine === order) reject(callId, error, failedId);
    }
  }

  function load(wanted: string | null): Promise<void> {
    if (session === null) return Promise.resolve();
    state = target === wanted && !expired(state.view) ? { ...state, isLoading: true } : { view: { stage: 'LOADING', callId: wanted }, detail: null, isLoading: true };
    target = wanted;
    running = check(wanted, ++order);
    notify();
    return running;
  }

  const join = (wanted: string | null) => (state.isLoading && target === wanted ? running : load(wanted));

  return {
    getState: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => void listeners.delete(listener);
    },
    /** key는 로그인마다 다른 값이고 로그아웃이면 null이다. 토큰만 갱신했으면 같은 값을 준다. */
    setSession(key: string | null) {
      if (key === session) return;
      session = key;
      order++;
      target = undefined;
      active = null;
      latest = -Infinity;
      receivedAt = 0;
      highest.clear();
      checkedAt.clear();
      state = IDLE;
      notify();
    },
    /** 알림이나 주소로 고른 호출을 연다. 진행 중인 다른 호출이 있어도 바꾸지 않는다. */
    open(callId: string): Promise<void> {
      if (session === null || detailPath(callId)) return join(callId);
      order++;
      target = undefined;
      settle({ stage: 'INVALID' });
      return Promise.resolve();
    },
    /** 진행 중인 호출을 서버에서 찾아 연다. */
    restore: () => join(null),
    /** 다시 연결됐거나 다시 시도할 때. 앞선 조회가 끝나지 않았어도 새로 읽는다. */
    refresh: () => (target === undefined ? Promise.resolve() : load(target)),
  };
}
