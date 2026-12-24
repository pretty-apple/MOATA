import { Button, Failure, Screen, useTask } from '@moata/shared';

import { ApplicationStatus } from '../features/application/status';
import { api, useSession } from '../features/auth/api';
import { Login } from '../features/auth/login';

export default function Home() {
  const { tokens } = useSession();
  const { busy, error, run } = useTask();
  if (!tokens) return <Login />;
  const logOut = () =>
    run(async () => {
      await api.request('DELETE', '/driver/auth/sessions/current');
      await api.setTokens(null);
    });
  return (
    <Screen
      label="기사 계정" title="로그인했어요"
      footer={
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="로그아웃" busy={busy} onPress={logOut} />
        </>
      }>
      <ApplicationStatus />
    </Screen>
  );
}
