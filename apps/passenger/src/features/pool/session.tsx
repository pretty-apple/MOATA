import { useTask } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { Redirect, useFocusEffect } from 'expo-router';
import { Fragment, useCallback, useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';
import { AppState } from 'react-native';

import { api, useSession } from '../auth/api';
import { createPoolApi, type LimitChanges } from './api';
import type { ReadComparison } from './comparison';
import { createConversion } from './conversion';
import {
  NO_DRAFT, createLive, createMatchingEditor, createNotify, createOnce, createPreferenceEditor, createProposalWrites, createVersions, isBehind,
  readLatestMatching, sessionKey, type Deadline, type Live, type Turn,
} from './state';

export const pool = createPoolApi(api);

const currentSession = () => {
  const tokens = api.getTokens();
  return tokens ? sessionKey(tokens.access_token) : '';
};

// 매칭 화면과 제안 화면이 본 번호를 함께 기억한다
const versions = createVersions();
export const acceptFor = (callId: string) => versions(currentSession(), callId);
const topOf = (callId: string) => versions.top(currentSession(), callId);

// 밀려난 조회나 다른 화면이 더 높은 번호를 보면 바로 다시 그린다
export const useTop = (callId: string): number => useSyncExternalStore(versions.subscribe, () => topOf(callId));

// 화면이 다시 만들어져도 같은 마감을 또 알리지 않게 화면 밖에서 기억한다
const isDue = createOnce();

type SessionProps = { id?: string; children: ReactNode };

// 로그인하기 전에는 아무것도 그리지 않는다. 로그인이나 ID가 바뀌면 key가 달라져 앞의 데이터가 모두 사라진다
export function CallSession({ id = '', children }: SessionProps) {
  const { ready, tokens } = useSession();
  if (!ready || !tokens) return null;
  return <Fragment key={JSON.stringify([sessionKey(tokens.access_token), id])}>{children}</Fragment>;
}

// 주소가 따로 있는 화면은 _layout의 로그인 구분에 없어 여기서 막는다
export function PoolSession(props: SessionProps) {
  const { ready, tokens } = useSession();
  return ready && !tokens ? <Redirect href="/" /> : <CallSession {...props} />;
}

export function useNow(): number {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

// 화면을 떠나거나 로그인이 바뀌면 진행 중이던 조회를 버리고 새로 조회하지도 않는다. 돌아오면 처음부터 다시 조회한다
export function useLive<T>(read: (turn: Turn) => Promise<T>, isDroppedOnFailure = false) {
  const [state, setState] = useState<Live<T>>({ seen: null, failure: null, busy: true });
  const isFocused = useRef(false);
  const [live] = useState(() => {
    const session = currentSession();
    return createLive<T>(
      () => isFocused.current && currentSession() === session,
      (change) => setState((old) => ({ ...old, ...change })),
      isDroppedOnFailure,
    );
  });
  const load = () => live.load(read);

  useFocusEffect(
    useCallback(() => {
      isFocused.current = true;
      void load();
      const back = AppState.addEventListener('change', (next) => {
        if (next === 'active') void load();
      });
      return () => {
        isFocused.current = false;
        back.remove();
      };
    }, []),
  );

  const { current, drop, isActive, isLoading } = live;
  return { ...state, isReady: !!state.seen && !state.busy && !state.failure, load, current, drop, isActive, isLoading };
}

type Loader = { isActive: () => boolean; isLoading: () => boolean; load: () => Promise<void> };

// 어느 화면을 보일지는 공용 진입이 정한다. notify는 다시 정하라고 알리기만 하고, refresh는 이 화면의 상세도 함께 조회한다
export function useRecheck(onChange: () => void, { isActive, isLoading, load }: Loader) {
  const latest = useRef(onChange);
  useEffect(() => {
    latest.current = onChange;
  }, [onChange]);
  const [notify] = useState(() => createNotify(isActive, () => latest.current()));
  const refresh = async () => {
    if (isLoading()) return;
    notify();
    await load();
  };
  return { notify, refresh };
}

// 기본 동승 조건 화면만 쓴다. 로그인이 바뀌면 PoolSession이 화면을 새로 만들어 편집값과 결과를 모르는 저장도 함께 버린다
export function usePreferences() {
  const [edits, setEdits] = useState<LimitChanges>({});
  const [editor] = useState(() => createPreferenceEditor(pool, randomUUID, setEdits, edits));
  const live = useLive(editor.read);
  const { busy: isSaving, error, run } = useTask();
  const screen = { ...live, edits, isSaving };
  return {
    ...screen, error,
    edit: (next: LimitChanges) => editor.edit(screen, next),
    // 보내지 않을 낡은 누름이 앞의 오류 안내를 지우지 않게 먼저 거른다
    save: () => {
      if (editor.canSave(screen)) void run(() => editor.save(screen));
    },
  };
}

// 매칭 화면만 쓴다. 로그인이나 호출이 바뀌면 CallSession이 화면을 새로 만들어 편집값과 결과를 모르는 저장도 함께 버린다
// onStart는 조회나 저장을 시작하는 바로 그때 부른다. 새로고침, 마감, 복귀처럼 어디서 시작했든 같다. 화면이 사는 동안 바뀌지 않는 함수여야 한다
export function useMatching(callId: string, onChange: () => void, onStart: () => void) {
  const top = useTop(callId);
  const [draft, setDraft] = useState(NO_DRAFT);
  const [editor] = useState(() =>
    createMatchingEditor({
      read: (turn) => readLatestMatching(() => pool.readMatching(callId), acceptFor(callId), turn),
      change: (version, changes, key) => pool.changeMatching(callId, version, changes, key),
      accept: () => acceptFor(callId),
      top: () => topOf(callId),
    }, callId, randomUUID, setDraft, draft),
  );
  const live = useLive((turn) => {
    onStart();
    return editor.read(turn);
  });
  const { notify, refresh } = useRecheck(onChange, live);
  const { busy: isSaving, error, run } = useTask();
  const screen = { ...live, isReady: live.isReady && live.current() === live.seen, draft, isSaving, notify };
  return {
    ...screen, error, refresh,
    isOutdated: !!live.seen && isBehind(live.seen.value, top),
    edit: (next: LimitChanges) => editor.edit(screen, next),
    // 보내지 않을 낡은 누름이 앞의 오류 안내를 지우지 않게 먼저 거른다
    save: () => {
      if (!editor.canSave(screen)) return;
      void run(() => {
        onStart();
        return editor.save(screen);
      });
    },
  };
}

// 떠난 화면에서 지난 마감은 쓰지 않고 남겨 두었다가 돌아왔을 때 알린다
export function useReloadAt(deadline: Deadline | null, now: number, callId: string, { isActive, load }: Loader, notify: () => void) {
  useEffect(() => {
    if (!isActive() || !isDue(deadline, now, currentSession(), callId)) return;
    notify();
    void load();
  }, [deadline?.key, deadline?.at, now]);
}

// 호출 상세가 만든다. 전환하면 원호출이 끝나 매칭 화면이 새로 열리므로, 결과를 모르는 전환을 매칭 화면에 두면 다시 물을 키를 잃는다
// isActive를 주는 useLive보다 뒤에 부른다. 화면에 돌아오면 부른 순서대로 실행되어, 앞서 부르면 아직 떠나 있는 것으로 보인다
// compare는 지금 방식과 바꿀 방식을 같은 기준으로 견주는 공급이다. 아직 주는 곳이 없어 비워 두며, 없으면 금액 조회만 보인다
export function useConversion(callId: string, listeners: Parameters<typeof createConversion>[3], compare: ReadComparison | null = null) {
  const latest = useRef(listeners);
  useEffect(() => {
    latest.current = listeners;
  });
  const [conversion] = useState(() =>
    createConversion({
      call: () => pool.readCall(callId),
      estimate: (mode) => pool.estimateConversion(callId, mode),
      convert: (body, key, canResend) => pool.convert(callId, body, key, canResend),
      compare,
      now: api.clock.now,
      top: () => topOf(callId),
    }, callId, randomUUID, {
      // 앱이 앞에 있지 않으면 화면을 보고 있어도 떠난 것이다. 보내거나 다른 화면으로 옮기지 않는다
      isActive: () => AppState.currentState === 'active' && latest.current.isActive(),
      onChange: () => latest.current.onChange(), onConverted: (next) => latest.current.onConverted(next),
    }),
  );
  // 떠나거나 앱이 가려지면(inactive, background) 보던 금액과 동의를 버린다. 결과를 모르는 전환은 남는다
  // 앱이 쉬는 동안 기기의 시계가 멈출 수 있어, 돌아오면 서버 시각을 다시 맞춘 뒤에만 기한을 본다
  // 가려진 사이 끝난 전환은 화면이나 앱으로 돌아왔을 때 한 번만 연다
  useFocusEffect(
    useCallback(() => {
      let isAway = AppState.currentState !== 'active';
      conversion.resume();
      const change = AppState.addEventListener('change', (next) => {
        if (next !== 'active') {
          isAway = true;
          conversion.leave();
          return;
        }
        if (isAway) api.clock.reset();
        isAway = false;
        conversion.resume();
      });
      return () => {
        change.remove();
        conversion.leave();
      };
    }, [conversion]),
  );
  return conversion;
}

// 호출·로그인마다 다시 생성하며, 제안 화면이 새 순번으로 열려도 응답은 이어진다.
export function useProposalWrites() {
  const [writes] = useState(() => createProposalWrites(randomUUID));
  return writes;
}
