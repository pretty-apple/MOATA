import { useTask } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { Redirect, useFocusEffect } from 'expo-router';
import { Fragment, useCallback, useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';
import { AppState } from 'react-native';

import { api, useSession } from '../auth/api';
import { createPoolApi, type LimitChanges } from './api';
import {
  NO_DRAFT, createLive, createMatchingEditor, createNotify, createOnce, createPendingKey, createPreferenceEditor, createVersions, isBehind, isDenied, isRefused,
  isUnsure, readLatestMatching, sessionKey, type Deadline, type Live, type Turn,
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
export function useMatching(callId: string, onChange: () => void) {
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
  const live = useLive(editor.read);
  const { notify, refresh } = useRecheck(onChange, live);
  const { busy: isSaving, error, run } = useTask();
  const screen = { ...live, isReady: live.isReady && live.current() === live.seen, draft, isSaving, notify };
  return {
    ...screen, error, refresh,
    isOutdated: !!live.seen && isBehind(live.seen.value, top),
    edit: (next: LimitChanges) => editor.edit(screen, next),
    // 보내지 않을 낡은 누름이 앞의 오류 안내를 지우지 않게 먼저 거른다
    save: () => {
      if (editor.canSave(screen)) void run(() => editor.save(screen));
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

// 성공하든 실패하든 다시 조회한 뒤에야 버튼이 풀린다. 권한이 거절되면 조회를 기다리지 않고 onDenied로 화면부터 비운다
// notify는 조회를 기다리지 않는다. 조회가 늦거나 실패해도 쓴 결과는 알려야 한다
export function useWrite(reload: () => Promise<void>, onDenied: () => void, notify: () => void) {
  const { busy, error, run } = useTask();
  const [keys] = useState(() => createPendingKey(randomUUID));
  const write = (request: unknown, send: (key: string) => Promise<unknown>) =>
    run(async () => {
      try {
        await send(keys.keyFor(request));
        keys.settle();
        notify();
      } catch (e) {
        if (isRefused(e)) keys.settle();
        if (isDenied(e)) onDenied();
        if (isUnsure(e)) notify();
        throw e;
      } finally {
        await reload();
      }
    });
  return { busy, error, write };
}
