import { useEffect, useState } from 'react';

import { showToast, Toast } from '../entry/toast';
import { api, type Me, useSession } from './api';

export function LoginToast() {
  const { tokens, session } = useSession();
  const [first] = useState(session);
  const isNew = !!tokens && session !== first;

  useEffect(() => {
    if (!isNew) return;
    let isHere = true;
    const show = (text: string) => {
      if (isHere) showToast(text);
    };
    api.inSession(session)<Me>('GET', '/customer/accounts/me').then(({ name }) => show(`${name}님, 로그인했습니다`), () => show('로그인했습니다'));
    return () => {
      isHere = false;
      showToast('');
    };
  }, [isNew, session]);

  return <Toast />;
}
