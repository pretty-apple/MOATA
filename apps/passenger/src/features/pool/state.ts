import type { Dispatch, FareEstimates, LimitChanges, LimitName, Limits, Matching, MatchingReceipt, Preferences, Proposal, Stop } from './api';

export const OPTIONS: Record<LimitName, number[]> = {
  walk_limit_minutes: [3, 5, 7, 8, 10],
  wait_limit_minutes: [5, 10, 15, 20],
  detour_limit_minutes: [3, 6, 10],
  max_size: [2, 3],
};
export const LIMITS = Object.keys(OPTIONS) as LimitName[];

export const LABELS: Record<LimitName, string> = {
  walk_limit_minutes: '승차 지점까지 걷는 시간',
  wait_limit_minutes: '상대를 기다리는 시간',
  detour_limit_minutes: '돌아가는 시간',
  max_size: '함께 타는 최대 인원',
};
export const limitText = (name: LimitName, value: number | null) => (value === null ? '정해지지 않음' : `${value}${name === 'max_size' ? '명' : '분'}`);

export const TEXT = {
  title: '기본 동승 조건',
  subtitle: '고른 조건을 내 계정에 저장해요.',
  editable: { title: '중형 택시 · 같은 성별끼리', body: '지금 이용 중인 호출의 조건은 바뀌지 않아요.' },
  locked: { title: '저장된 조건은 여기서 바꿀 수 없어요', body: '지금은 중형 택시를 같은 성별끼리 타는 조건만 바꿀 수 있어요.' },
  save: '저장하기',
  loading: '불러오는 중',
  reload: '다시 불러오기',
  failed: '잠시 후 다시 시도해 주세요.',
};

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
  message: e instanceof Error && 'status' in e ? e.message : TEXT.failed,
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

type ProposalReads = { reload: () => Promise<void>; drop: () => void };
type BoundProposalReads = ProposalReads & { detached: Promise<void>; detach: () => void };

function createProposalWrite(newKey: () => string) {
  const keys = createPendingKey(newKey);
  const listeners = new Set<() => void>();
  let reads: BoundProposalReads | null = null;
  let state = { busy: false, error: '' };
  const show = (next: typeof state) => {
    state = next;
    listeners.forEach((listener) => listener());
  };
  return {
    get: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => void listeners.delete(listener);
    },
    bind(next: ProposalReads) {
      let detach!: () => void;
      const detached = new Promise<void>((resolve) => { detach = resolve; });
      const binding = { ...next, detached, detach };
      reads?.detach();
      reads = binding;
      return () => {
        if (reads === binding) reads = null;
        detach();
      };
    },
    async write(request: unknown, send: (key: string) => Promise<unknown>, reloadEntry: () => Promise<void>) {
      if (state.busy || !reads) return;
      show({ busy: true, error: '' });
      let error = '';
      let recheck = true;
      try {
        await send(keys.keyFor(request));
        keys.settle();
      } catch (e) {
        if (isRefused(e)) keys.settle();
        if (isDenied(e)) reads?.drop();
        recheck = isUnsure(e);
        error = failureOf(e).message;
      } finally {
        // 진입 조회는 상태를 알린다. 답변 완료는 현재 제안 화면의 조회에만 맞춘다.
        if (recheck) void reloadEntry().catch(() => {});
        for (let current = reads; current; current = reads) {
          await Promise.race([current.reload().catch(() => {}), current.detached]);
          if (reads === current) break;
        }
        show({ busy: false, error });
      }
    },
  };
}

export type ProposalWrite = ReturnType<typeof createProposalWrite>;

export function createProposalWrites(newKey: () => string) {
  const byProposal = new Map<string, ProposalWrite>();
  return (proposalId: string): ProposalWrite => {
    let writer = byProposal.get(proposalId);
    if (!writer) {
      writer = createProposalWrite(newKey);
      byProposal.set(proposalId, writer);
    }
    return writer;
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
// top은 읽기만 하고, subscribe는 번호가 높아질 때마다 알린다. 보여 주던 화면이 타이머를 기다리지 않고 낡은 내용을 거둔다
export function createVersions() {
  const highest = new Map<string, number>();
  const listeners = new Set<() => void>();
  const keyOf = (session: string, callId: string) => JSON.stringify([session, callId]);
  const acceptOf = (session: string, callId: string): Accept =>
    (...seen) => {
      const key = keyOf(session, callId);
      const before = highest.get(key) ?? 0;
      const mine = seen.filter((one) => one.call_id === callId && isVersion(one.state_version)).map((one) => one.state_version);
      const top = Math.max(before, ...mine);
      highest.set(key, top);
      if (top > before) listeners.forEach((notify) => notify());
      return mine.length === seen.length && mine.every((version) => version === top);
    };
  return Object.assign(acceptOf, {
    top: (session: string, callId: string): number => highest.get(keyOf(session, callId)) ?? 0,
    subscribe(notify: () => void): () => void {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
  });
}

export const isBehind = (one: Pick<Versioned, 'state_version'>, top: number): boolean => one.state_version < top;

// 더 높은 번호를 보았으면 맞지 않는 제안으로 본다. 번호만으로는 끝났는지 알 수 없어 다시 조회하게 한다
export const latestConfirmed = (value: Confirmed, top: number): Confirmed =>
  value.isMatched && isBehind(value.proposal, top) ? { ...value, isMatched: false } : value;

type RadioKey = { key: string; repeat?: boolean; altKey?: boolean; ctrlKey?: boolean; metaKey?: boolean; preventDefault: () => void };
const STEPS: Record<string, number> = { ' ': 0, ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 };

// 웹의 라디오 묶음에서 누른 키로 고를 값. 누르고 있어 되풀이된 키는 스크롤만 막는다
export function radioKey(event: RadioKey, values: number[], isOff: (value: number) => boolean, focused: number): number | null {
  const step = STEPS[event.key];
  if (step === undefined || event.altKey || event.ctrlKey || event.metaKey) return null;
  event.preventDefault();
  if (event.repeat) return null;
  const count = values.length;
  for (let i = 1; i <= count; i++) {
    const next = values[(values.indexOf(focused) + step * i + count) % count];
    if (!isOff(next)) return next;
  }
  return null;
}

// Tab으로 들어갈 선택지 하나. 모두 꺼져 있으면 없다
export function radioTab(values: number[], isOff: (value: number) => boolean, chosen: number | null): number | null {
  const open = values.filter((value) => !isOff(value));
  return open.find((value) => value === chosen) ?? open[0] ?? null;
}

// 초점이 묶음 안에 있는데 Tab 대상이 아니면 옮길 선택지. 밖에 있거나 모두 꺼져 있으면 옮기지 않는다
export const radioRefocus = (values: number[], tab: number | null, isFocused: (value: number) => boolean): number | null =>
  tab !== null && !isFocused(tab) && values.some(isFocused) ? tab : null;

type PreferencesApi = { readPreferences: () => Promise<Preferences>; savePreferences: (changes: LimitChanges, key: string) => Promise<unknown> };
// seen, edits, isReady, isSaving은 콜백을 만든 화면이 그린 것이고, current는 부를 때의 조회다
type PreferenceScreen = { seen: Seen<Preferences> | null; edits: LimitChanges; isReady: boolean; isSaving: boolean; current: () => Seen<Preferences> | null; load: () => Promise<void>; drop: () => void };

// 기본 동승 조건 화면의 편집값과, 결과를 모르는 저장 한 건(키와 본문)을 따로 둔다.
// 저장이 일부만 조회와 같아졌을 때 남은 편집값을 새 키로 보내면 그사이 다른 기기가 바꾼 값을 덮는다. 고치지 않은 재시도는 처음 키와 본문 그대로 보내, 이미 저장됐다면 서버가 첫 응답만 다시 주게 한다.
// 처음 저장이 서버에 남지 않았다면 재시도가 첫 쓰기가 된다. 이때 다른 기기의 값을 덮는 것까지는 막지 못한다
// edits는 화면이 처음 그린 바로 그 객체여야 한다. 편집값의 판본을 객체로 가린다
export function createPreferenceEditor(api: PreferencesApi, newKey: () => string, show: (edits: LimitChanges) => void, edits: LimitChanges) {
  let unconfirmed: { key: string; body: LimitChanges } | null = null;
  let saving = false;

  const isSame = (other: LimitChanges) => LIMITS.every((name) => edits[name] === other[name]);
  const set = (next: LimitChanges) => {
    edits = { ...next };
    if (!Object.keys(edits).length) unconfirmed = null;
    show(edits);
  };
  // 값이 같아도 그사이 다시 조회했거나 고쳤으면 낡은 화면이다. 조회 중이거나 실패했거나 떠난 화면이면 current가 null이다.
  // 잠긴 채 그린 화면의 콜백은 저장이 끝나 잠금이 풀린 뒤에 불러도 쓰지 않는다
  const canEdit = (screen: PreferenceScreen) => {
    const now = screen.current();
    return screen.isReady && !screen.isSaving && !saving && !!now && now === screen.seen && edits === screen.edits && isSupported(now.value);
  };
  const canSave = (screen: PreferenceScreen) => canEdit(screen) && Object.keys(edits).length > 0;

  return {
    // 조회는 같아진 편집값만 뺀다. 거절되면 모두 버린다
    async read({ isCurrent }: Pick<Turn, 'isCurrent'>): Promise<Preferences> {
      try {
        const saved = await api.readPreferences();
        if (isCurrent()) set(changedFields(saved, edits));
        return saved;
      } catch (e) {
        if (isCurrent() && isRefused(e)) set({});
        throw e;
      }
    },
    canSave,
    edit(screen: PreferenceScreen, next: LimitChanges): void {
      if (!canEdit(screen) || isSame(next)) return;
      unconfirmed = null;
      set(next);
    },
    async save(screen: PreferenceScreen): Promise<void> {
      if (!canSave(screen)) return;
      const { load, drop } = screen;
      const { key, body } = (unconfirmed ??= { key: newKey(), body: edits });
      saving = true;
      try {
        await api.savePreferences(body, key);
        set({});
      } catch (e) {
        if (isRefused(e)) unconfirmed = null;
        if (isDenied(e)) {
          drop();
          set({});
        }
        throw e;
      } finally {
        await load();
        saving = false;
      }
    },
  };
}

// version은 고를 때 보고 있던 순번이다. isDropped는 그사이 상태가 바뀌어 고른 값을 지웠으니 다시 골라야 한다는 뜻이다
export type MatchingDraft = { version: number; changes: LimitChanges; isDropped: boolean };
export const NO_DRAFT: MatchingDraft = { version: -1, changes: {}, isDropped: false };

type MatchingApi = {
  read: (turn: Turn) => Promise<Matching>;
  change: (version: number, changes: LimitChanges, key: string) => Promise<MatchingReceipt>;
  accept: () => Accept; // 부른 때의 로그인에 묶인다
  top: () => number;
};
// seen, draft, isReady, isSaving은 콜백을 만든 화면이 그린 것이고, current는 부를 때의 조회다
type MatchingScreen = {
  seen: Seen<Matching> | null; draft: MatchingDraft; isReady: boolean; isSaving: boolean;
  current: () => Seen<Matching> | null; load: () => Promise<void>; drop: () => void; notify: () => void;
};

// 호출의 동승 조건 편집값과, 결과를 모르는 저장 한 건(순번, 키, 본문)을 함께 둔다.
// 순번이나 보낼 내용이 바뀐 조회를 받으면 둘 다 버린다. 남은 편집값을 새 순번으로 보내면 다른 기기가 바꾼 값을 덮는다
// draft는 화면이 처음 그린 바로 그 객체여야 한다. 편집값의 판본을 객체로 가린다
export function createMatchingEditor(api: MatchingApi, callId: string, newKey: () => string, show: (draft: MatchingDraft) => void, draft: MatchingDraft) {
  let unconfirmed: { version: number; key: string; body: LimitChanges } | null = null;
  let saving = false;

  const isSame = (changes: LimitChanges) => LIMITS.every((name) => draft.changes[name] === changes[name]);
  const set = (next: MatchingDraft) => {
    unconfirmed = null;
    draft = { ...next };
    show(draft);
  };
  const passedOf = (seen: Seen<Matching>) => secondsSince(seen.at, Date.now());
  // 그린 때와 부를 때 모두 쓸 수 있는 조회여야 한다. 낡은 화면이면 null이다
  const editable = (screen: MatchingScreen): Seen<Matching> | null => {
    const now = screen.current();
    const isUsable =
      screen.isReady && !screen.isSaving && !saving && !!now && now === screen.seen && draft === screen.draft &&
      !isBehind(now.value, api.top()) && canEditMatching(now.value, callId, passedOf(now));
    return isUsable ? now : null;
  };
  const canSave = (screen: MatchingScreen): boolean => {
    const now = editable(screen);
    return !!now && now.value.state_version === draft.version && !!matchingChanges(now.value, callId, draft.changes, passedOf(now));
  };
  const follow = (m: Matching) => {
    if (!Object.keys(draft.changes).length) return;
    const rest = changedFields(m.preferences, draft.changes);
    if (m.state_version === draft.version && isSame(rest)) return;
    set({ ...NO_DRAFT, isDropped: Object.keys(rest).length > 0 });
  };

  return {
    async read(turn: Turn): Promise<Matching> {
      try {
        const m = await api.read(turn);
        if (turn.isCurrent()) follow(m);
        return m;
      } catch (e) {
        if (turn.isCurrent() && isRefused(e)) set(NO_DRAFT);
        throw e;
      }
    },
    canSave,
    edit(screen: MatchingScreen, next: LimitChanges): void {
      const now = editable(screen);
      if (!now) return;
      const { preferences, elapsed_seconds, state_version } = now.value;
      const changes = changedFields(preferences, next);
      const wait = changes.wait_limit_minutes;
      if (isSame(changes)) return;
      if (wait !== undefined && wait !== draft.changes.wait_limit_minutes && !isWaitOpen(wait, elapsed_seconds + passedOf(now))) return;
      set({ version: state_version, changes, isDropped: false });
    },
    // notify는 조회를 기다리지 않는다. 조회가 늦거나 실패해도 쓴 결과는 알려야 한다
    async save(screen: MatchingScreen): Promise<void> {
      if (!canSave(screen)) return;
      const { load, drop, notify } = screen;
      const { version, key, body } = (unconfirmed ??= { version: draft.version, key: newKey(), body: draft.changes });
      const accept = api.accept(); // 답이 오기 전에 로그인이 바뀌어도 보낸 로그인의 번호로 기억한다
      saving = true;
      try {
        const receipt: MatchingReceipt | null | undefined = await api.change(version, body, key);
        // 이 호출의 결과인지 알 수 없거나 보낸 순번보다 낮은 답은 성공으로 보지 않는다. 결과를 모르는 저장이라 키와 본문을 남긴다
        // 안전한 정수를 넘는 번호를 기억하면 뒤이은 정상 조회가 모두 낡은 것이 되므로 기억하기 전에 막는다
        if (!receipt || receipt.call_id !== callId || !isVersion(receipt.state_version) || !Number.isSafeInteger(receipt.state_version) || isBehind(receipt, version)) throw new Error(TEXT.failed);
        // 다시 받은 첫 응답이면 이미 본 번호보다 낮을 수 있다. 그래도 저장은 된 것이고, 기억한 번호는 낮아지지 않는다
        accept(receipt);
        set(NO_DRAFT);
        notify();
      } catch (e) {
        if (isRefused(e)) unconfirmed = null;
        if (isDenied(e)) {
          drop();
          set(NO_DRAFT);
        }
        if (isUnsure(e)) notify();
        throw e;
      } finally {
        await load();
        saving = false;
      }
    },
  };
}

// shown은 이 조회를 시작할 때 보여 주던 값이다. 형식은 조회하는 쪽만 안다
export type Turn = { isCurrent: () => boolean; discard: () => void; shown?: unknown };
export type Seen<T> = { value: T; at: number; receivedAt: number };
export type Live<T> = { seen: Seen<T> | null; failure: Failed | null; busy: boolean };

// at은 조회를 시작한 때다. 답이 늦게 와도 남은 시간을 길게 보여 주지 않는다. receivedAt은 답을 받은 때로, 마감 뒤 조회가 이르지 않게 한다
export function createLive<T>(isActive: () => boolean, show: (change: Partial<Live<T>>) => void, isDroppedOnFailure = false) {
  const inOrder = createLatest();
  let fresh: Seen<T> | null = null;
  let shown: T | null = null;
  let loading = false;
  const put = (change: Partial<Live<T>>) => {
    if (change.seen !== undefined) shown = change.seen && change.seen.value;
    show(change);
  };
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
        put({ busy: true });
        try {
          const value = await read({ isCurrent, discard: () => void (isCurrent() && put({ seen: null })), shown });
          if (!isCurrent()) return;
          loading = false;
          fresh = { value, at, receivedAt: Date.now() };
          put({ seen: fresh, failure: null, busy: false });
        } catch (e) {
          if (!isCurrent()) return;
          loading = false;
          const failure = failureOf(e);
          put({ failure, busy: false, ...(isDroppedOnFailure || failure.isFinal ? { seen: null } : {}) });
        }
      });
    },
    // 쓰기는 이 값으로만 한다. 조회 중이거나 조회에 실패했거나 떠난 화면이면 null이다
    current: (): Seen<T> | null => (isActive() ? fresh : null),
    // 권한이 거절되면 다시 조회하기 전에 부른다. 떠난 화면이어도 버린다. 진행 중이던 조회는 뒤이은 load가 밀어낸다
    drop(): void {
      fresh = null;
      put({ seen: null, failure: null });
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

const isAmount = (value: unknown): value is number => Number.isSafeInteger(value) && Number(value) >= 0;
const isCount = (value: unknown): value is number => isAmount(value) && value > 0;

// 예상 분담금은 답을 기다리거나 기사를 찾는 동안, 마감 전의 맞는 제안에만 보인다
export const canShowFare = (entry: Entry, { proposal: p, dispatch: d, isMatched }: Confirmed, now: number): boolean =>
  isMatched && isAgreed(entry, p, d) && ['REP_PENDING', 'DRIVER_PENDING'].includes(p.status) && isCount(p.version) && now < Date.parse(p.expires_at);

// 이 제안의 견적이고 금액끼리 맞는지 본다. 제안에는 견적 번호가 없어 quote_id는 형식만 볼 수 있다
// ID와 version이 같아도 금액은 다를 수 있다. 제안의 금액과 한 화면에 보이므로 서로 같아야 하고, 제안에 금액이 없으면 확인하지 못한 견적이다
export function isFareOf(fare: FareEstimates | null | undefined, p: Proposal): fare is FareEstimates {
  if (!fare || fare.proposal_id !== p.proposal_id || fare.call_id !== p.call_id || fare.version !== p.version) return false;
  const { quote_id, solo_fare_estimate_krw: solo, party_fare_estimate_krw: party, party_fare_cap_krw: cap, my_fare_estimate_krw: mine, segments } = fare;
  if (solo !== p.solo_fare_est || party !== p.pooled_fare_est || cap !== p.fare_cap) return false;
  if (typeof quote_id !== 'string' || !/^q_[0-9a-f]{32}$/.test(quote_id)) return false;
  if (![solo, party, cap, mine].every(isAmount) || mine > party || party > cap || fare.saving_krw !== solo - party) return false;
  if (!Array.isArray(segments) || !segments.length) return false;
  let [last, sum] = [0, 0];
  for (const one of segments) {
    if (!one || !isCount(one.sequence) || one.sequence <= last || !isCount(one.rider_count) || !isAmount(one.fare_estimate_krw) || !isAmount(one.my_amount_krw)) return false;
    last = one.sequence;
    sum += one.my_amount_krw;
  }
  return Number.isSafeInteger(sum) && sum === mine;
}

// 견적을 받는 사이 제안이 그대로였는지 본다. 번호가 같아도 금액이 바뀌었으면 다른 제안이다. 두 조회끼리 맞는지는 isAgreed가 본다
const isUnchanged = ({ proposal, dispatch }: Confirmed, p: Proposal, d: Dispatch): boolean =>
  ([
    'proposal_id', 'call_id', 'version', 'status', 'expires_at', 'is_representative', 'is_response_required', 'decision', 'state_version',
    'solo_fare_est', 'pooled_fare_est', 'fare_cap',
  ] as const).every((name) => proposal[name] === p[name]) &&
  (['call_id', 'call_status', 'dispatch_status', 'state_version'] as const).every((name) => dispatch[name] === d[name]);

// basis는 견적을 조회할 때 쓸 수 있던 제안이다. 실패도 basis에 묶어 다음 제안의 실패로 보이지 않게 한다
export type FareRead = { basis: Seen<Confirmed>; fare: FareEstimates | null };
type FareReads = { fare: () => Promise<FareEstimates>; pair: () => Promise<[Proposal, Dispatch]> };

// 맞는 제안이 있을 때만 견적을 조회하고, 받은 뒤 제안을 다시 읽어 그대로일 때만 쓴다. 실패해도 던지지 않아 제안과 답에는 영향을 주지 않는다
// pair는 견주기만 하고 accept에 넘기지 않는다. 그 번호를 기억하면 늦게 온 견적 때문에 보여 주던 제안과 답을 거두게 된다
// accept에는 제안 조회가 이미 기억한 basis만 넘긴다. 번호를 올리지 않고 지금도 가장 높은 번호인지만 본다
export async function readFare(entry: Entry, reads: FareReads, current: () => Seen<Confirmed> | null, accept: Accept, { isCurrent }: Pick<Turn, 'isCurrent'>): Promise<FareRead | null> {
  const basis = current();
  if (!basis || !canShowFare(entry, basis.value, Date.now())) return null;
  const isLatest = () => accept(basis.value.proposal, basis.value.dispatch);
  if (!isLatest()) return null;
  const isSameTurn = () => isCurrent() && current() === basis;
  try {
    const fare = await reads.fare();
    if (!isSameTurn() || !isFareOf(fare, basis.value.proposal)) return { basis, fare: null };
    const [p, d] = await reads.pair();
    const isRight = isSameTurn() && isLatest() && isUnchanged(basis.value, p, d) && canShowFare(entry, { proposal: p, dispatch: d, isMatched: true }, Date.now());
    return { basis, fare: isRight ? fare : null };
  } catch {
    return { basis, fare: null };
  }
}

// 예상 분담금 줄에 보일 것. null이면 줄도 오류도 두지 않는다. 다른 제안에서 받은 견적은 아직 받지 못한 것으로 본다
export function fareLine(entry: Entry, shown: Seen<Confirmed> | null, top: number, read: FareRead | null, isIdle: boolean, now: number): number | 'loading' | 'failed' | null {
  if (!isIdle || !shown || !canShowFare(entry, latestConfirmed(shown.value, top), now)) return null;
  if (!read || read.basis !== shown) return 'loading';
  return read.fare ? read.fare.my_fare_estimate_krw : 'failed';
}

export const won = (amount: number) => `${amount.toLocaleString('ko-KR')}원`;
export const savingText = (solo: number, pooled: number) => (solo > pooled ? won(solo - pooled) : '없음');
export const minutesText = (seconds: number | null) => (seconds === null ? '계산 중' : seconds <= 0 ? '0초' : `약 ${Math.ceil(seconds / 60)}분`);
export const timeText = (iso: string) => new Date(iso).toLocaleTimeString('ko-KR', { hour: 'numeric', minute: '2-digit' });

export function dropoffText(stops: Stop[]): string {
  const mine = [...stops].sort((a, b) => a.sequence - b.sequence).flatMap((stop, i) => (stop.is_mine ? [`${i + 1}번째`] : []));
  return mine.length ? `${stops.length}곳 중 ${mine.join(', ')}` : '계산 중';
}
