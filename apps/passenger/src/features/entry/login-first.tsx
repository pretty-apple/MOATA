import { useFocusEffect, useRouter } from 'expo-router';
import { Fragment, useCallback, type ReactNode } from 'react';

import { useSession } from '../auth/api';
import { pathOf, setPendingPath, type Target } from './entry';

export function LoginFirst({ type, id, children }: Target & { children: ReactNode }) {
  const router = useRouter();
  const { tokens, session } = useSession();
  const loggedIn = !!tokens;
  useFocusEffect(
    useCallback(() => {
      setPendingPath(loggedIn ? null : pathOf({ type, id }));
      if (!loggedIn) router.replace('/');
    }, [loggedIn, type, id]),
  );
  return loggedIn ? <Fragment key={session}>{children}</Fragment> : null; // 계정이 바뀌면 이전 계정의 내용을 바로 지운다
}
