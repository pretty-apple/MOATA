import { Button, color, Failure, LinkRow, Pair, Screen } from '@moata/shared';
import { useRouter } from 'expo-router';
import { ActivityIndicator } from 'react-native';

import { useApplication } from '../features/application/api';
import { ApplicationForm } from '../features/application/form';
import { ApplicationAction, ApplicationStatus, statusTitle } from '../features/application/status';
import { useSession } from '../features/auth/api';
import { useLogOut } from '../features/auth/log-out';
import { Login } from '../features/auth/login';
import { MainBar } from '../features/entry/main-bar';
import { OfferCard } from '../features/offer/card';
import { DutyAction, DutyCard, STATUS } from '../features/shift/card';
import { useDuty } from '../features/shift/provider';

export default function Home() {
  const { tokens, session } = useSession();
  return tokens ? <Account key={session} /> : <Login />;
}

function Account() {
  const router = useRouter();
  const { state, error, load } = useApplication();
  const { me, current } = useDuty().state;
  const leaving = useLogOut();
  const isDriver = !!(state?.vehicle || me?.vehicle || me?.shift);
  const application = state?.application;
  const failure = error ? (
    <>
      <Failure>{error}</Failure>
      <Button kind="outline" title="다시 시도" onPress={load} />
    </>
  ) : null;
  const support = (kind: 'outline' | 'plain') => <Button kind={kind} title="고객센터" onPress={() => router.push('/support')} />;
  const logOut = (kind: 'outline' | 'plain') => <Button kind={kind} title="로그아웃" busy={leaving.busy} onPress={leaving.logOut} />;
  const withdraw = <Button kind="plain" title="회원 탈퇴" onPress={() => router.push('/withdraw')} />;
  if (state && !application && !me?.shift)
    return <ApplicationForm {...state} onSent={load} extra={<>{failure}<Failure>{leaving.error}</Failure>{logOut('outline')}{support('plain')}{withdraw}</>} />;

  if (isDriver) {
    const changing = application && !(state.vehicle && application.status === 'APPROVED');
    return (
      <Screen
        label="기사 계정" title={me ? `${me.name} 기사` : '기사님, 반가워요'} badge={current ? STATUS[current.duty_status] : undefined}
        footer={<DutyAction />} bar={<MainBar active="운행" />}>
        {failure}
        <OfferCard />
        <DutyCard />
        <LinkRow icon="pin" title="승차장 현황" sub="진입로별 혼잡도를 볼 수 있어요" onPress={() => router.push('/congestion')} />
        {changing ? <><ApplicationStatus {...state} /><ApplicationAction status={application.status} onRefresh={load} /></> : null}
      </Screen>
    );
  }

  const isWaiting = application?.status === 'SUBMITTED';
  return (
    <Screen
      label="등록 심사" title={application ? statusTitle(state!) : '심사 상태'}
      footer={
        <>
          <Failure>{leaving.error}</Failure>
          {application ? (
            <Pair left={isWaiting ? logOut('outline') : support('outline')}><ApplicationAction status={application.status} onRefresh={load} /></Pair>
          ) : logOut('outline')}
          {application && !isWaiting ? logOut('plain') : support('plain')}
          {withdraw}
        </>
      }>
      {failure}
      <OfferCard />
      {application ? <ApplicationStatus {...state!} /> : error ? null : <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />}
    </Screen>
  );
}
