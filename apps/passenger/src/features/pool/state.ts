import type { LimitChanges, LimitName, Limits, Preferences } from './api';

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

export type Failed = { message: string; isFinal: boolean };

const statusOf = (e: unknown) => (e instanceof Error && 'status' in e ? Number(e.status) : 0);

// 서버가 처리하지 않겠다고 답한 것. 연결이 끊기거나 서버가 아프면 처리됐는지 알 수 없다
export function isRefused(e: unknown): boolean {
  const status = statusOf(e);
  return status >= 400 && status < 500 && status !== 408 && status !== 429;
}

// 볼 권한부터 사라졌을 수 있는 거절. 앞서 받은 내용도 더 보여 주지 않는다
export const isDenied = (e: unknown): boolean => [401, 403, 404].includes(statusOf(e));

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

export function changedFields(saved: Limits, draft: LimitChanges): LimitChanges {
  return Object.fromEntries(LIMITS.filter((name) => draft[name] !== undefined && draft[name] !== saved[name]).map((name) => [name, draft[name]]));
}

// 저장값과 같은 값을 고르면 편집값에서 뺀다. 남겨 두면 저장값이 바뀐 뒤 고치지 않은 값이 변경으로 되살아난다
export const chooseLimit = (saved: Limits, draft: LimitChanges, name: LimitName, value: number): LimitChanges =>
  changedFields(saved, { ...draft, [name]: value });

// 이 앱은 중형 동성 조건만 고친다. 다른 조건이면 보여 주기만 한다
export const isSupported = (p: Pick<Preferences, 'taxi_type' | 'gender_rule'>) => p.taxi_type === 'MEDIUM' && p.gender_rule === 'SAME_GENDER';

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
