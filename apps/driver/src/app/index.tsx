import { Button, Failure, Screen, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { ActivityIndicator } from 'react-native';

import { useApplication } from '../features/application/api';
import { ApplicationForm } from '../features/application/form';
import { ApplicationStatus, statusTitle } from '../features/application/status';
import { api, useSession } from '../features/auth/api';
import { Login } from '../features/auth/login';

export default function Home() {
  const { tokens } = useSession();
  return tokens ? <Account /> : <Login />;
}

function Account() {
  const router = useRouter();
  const { state, error, load } = useApplication();
  const leaving = useTask();
  const logOut = () =>
    leaving.run(async () => {
      await api.request('DELETE', '/driver/auth/sessions/current');
      await api.setTokens(null);
    });
  if (state && !state.application && !error) return <ApplicationForm {...state} onSent={load} onLogOut={logOut} />;
  return (
    <Screen
      label={state?.vehicle ? '기사 계정' : '등록 심사'} title={state?.application ? statusTitle(state) : '심사 상태'}
      footer={
        <>
          <Failure>{leaving.error}</Failure>
          <Button kind="soft" title="고객센터" onPress={() => router.push('/support')} />
          <Button kind="soft" title="로그아웃" busy={leaving.busy} onPress={logOut} />
          <Button kind="plain" title="회원 탈퇴" onPress={() => router.push('/withdraw')} />
        </>
      }>
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="다시 시도" onPress={load} />
        </>
      ) : null}
      {state?.application ? <ApplicationStatus {...state} onRefresh={load} /> : error ? null : <ActivityIndicator accessibilityLabel="불러오는 중" />}
    </Screen>
  );
}
