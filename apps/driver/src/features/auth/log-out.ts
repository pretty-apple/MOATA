import { useTask } from '@moata/shared';

import { api } from './api';

export function useLogOut() {
  const { busy, error, run } = useTask();
  const logOut = () =>
    run(async () => {
      await api.request('DELETE', '/driver/auth/sessions/current');
      await api.setTokens(null);
    });
  return { busy, error, logOut };
}
