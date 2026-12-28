import { useTask } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { Redirect, useFocusEffect } from 'expo-router';
import { Fragment, useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { AppState } from 'react-native';

import { api, useSession } from '../auth/api';
import { createPoolApi, type LimitChanges, type Limits } from './api';
import {
  changedFields, createLive, createPendingKey, createPreferenceEditor, isDenied, isRefused, sessionKey, type Failed, type Live, type Turn,
} from './state';

export const pool = createPoolApi(api);

const currentSession = () => {
  const tokens = api.getTokens();
  return tokens ? sessionKey(tokens.access_token) : '';
};

// 주소가 따로 있는 화면은 _layout의 로그인 구분에 없어 여기서 막는다
export function PoolSession({ children }: { children: ReactNode }) {
  const { ready, tokens } = useSession();
  if (!ready) return null;
  if (!tokens) return <Redirect href="/" />;
  return <Fragment key={sessionKey(tokens.access_token)}>{children}</Fragment>;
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

// 새로 조회한 저장값과 같아진 편집값은 버린다. 조회가 거절되면 모두 버린다
export function useDraft(saved: Limits | null, failure: Failed | null) {
  const [draft, setDraft] = useState<LimitChanges>({});
  useEffect(() => {
    if (saved) setDraft((old) => changedFields(saved, old));
  }, [saved]);
  useEffect(() => {
    if (failure?.isFinal) setDraft({});
  }, [failure]);
  return [draft, setDraft] as const;
}

// 성공하든 실패하든 다시 조회한 뒤에야 버튼이 풀린다. 권한이 거절되면 조회를 기다리지 않고 onDenied로 화면부터 비운다. 편집값을 보내는 화면은 draft를 넘겨, 편집값이 달라지면 앞의 키를 버린다
export function useWrite(reload: () => Promise<void>, onDenied: () => void, draft: LimitChanges) {
  const { busy, error, run } = useTask();
  const [keys] = useState(() => createPendingKey(randomUUID));
  useEffect(() => {
    keys.follow(draft);
  }, [draft]);
  const write = (request: unknown, send: (key: string) => Promise<unknown>, onDone?: () => void) =>
    run(async () => {
      try {
        await send(keys.keyFor(request));
        keys.settle();
        onDone?.();
      } catch (e) {
        if (isRefused(e)) keys.settle();
        if (isDenied(e)) onDenied();
        throw e;
      } finally {
        await reload();
      }
    });
  return { busy, error, write };
}
