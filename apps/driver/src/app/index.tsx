import { Button, Failure, Screen, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { ActivityIndicator } from 'react-native';

import { useApplication } from '../features/application/api';
import { ApplicationForm } from '../features/application/form';
import { ApplicationStatus, statusTitle } from '../features/application/status';
import { api, useSession } from '../features/auth/api';
import { Login } from '../features/auth/login';
import { HandsFree } from '../features/boarding/hands-free';
import { VoiceChoice } from '../features/boarding/voice-choice';
import { MainBar } from '../features/entry/main-bar';
import { OfferCard } from '../features/offer/card';
import { DutyCard } from '../features/shift/card';
import { useDuty } from '../features/shift/provider';

export default function Home() {
  const { tokens, session } = useSession();
  return tokens ? <Account key={session} /> : <Login />;
}

function Account() {
  const router = useRouter();
  const { state, error, load } = useApplication();
  const { me } = useDuty().state;
  const leaving = useTask();
  const logOut = () =>
    leaving.run(async () => {
      await api.request('DELETE', '/driver/auth/sessions/current');
      await api.setTokens(null);
    });
  const isRegistered = !!state?.vehicle;
  const account = (
    <>
      <Failure>{leaving.error}</Failure>
      {__DEV__ ? <Button title="길 안내 시연 (개발용)" onPress={() => router.push('/trip/demo')} /> : null}
      {isRegistered ? (
        <>
          <Button kind="soft" title="승차장 현황" onPress={() => router.push('/congestion')} />
          <Button kind="soft" title="운행 내역" onPress={() => router.push('/history')} />
        </>
      ) : null}
      <Button kind="soft" title="고객센터" onPress={() => router.push('/support')} />
      <Button kind="soft" title="로그아웃" busy={leaving.busy} onPress={logOut} />
      <Button kind="plain" title="회원 탈퇴" onPress={() => router.push('/withdraw')} />
    </>
  );
  const failure = error ? (
    <>
      <Failure>{error}</Failure>
      <Button kind="soft" title="다시 시도" onPress={load} />
    </>
  ) : null;
  if (state && !state.application && !me?.shift) return <ApplicationForm {...state} onSent={load} extra={<>{failure}{account}</>} />;
  return (
    <Screen
      label={state?.vehicle ? '기사 계정' : '등록 심사'} title={state?.application ? statusTitle(state) : '심사 상태'}
      footer={account} bar={isRegistered ? <MainBar active="운행" /> : null}>
      {failure}
      {state?.vehicle || me?.vehicle || me?.shift ? <DutyCard /> : null}
      <OfferCard />
      {state?.vehicle ? <><HandsFree /><VoiceChoice /></> : null}
      {state?.application ? <ApplicationStatus {...state} onRefresh={load} /> : error ? null : <ActivityIndicator accessibilityLabel="불러오는 중" />}
    </Screen>
  );
}
