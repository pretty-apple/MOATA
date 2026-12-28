import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, type ReactNode } from 'react';

import { useSession } from '../auth/api';
import { pathOf, setPendingPath, type Target } from './entry';

export function LoginFirst({ type, id, children }: Target & { children: ReactNode }) {
  const router = useRouter();
  const loggedIn = !!useSession().tokens;
  useFocusEffect(
    useCallback(() => {
      setPendingPath(loggedIn ? null : pathOf({ type, id }));
      if (!loggedIn) router.replace('/');
    }, [loggedIn, type, id]),
  );
  return loggedIn ? children : null;
}
