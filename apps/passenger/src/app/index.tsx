import { Button, Note, Screen, color } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useEffect } from 'react';
import { ActivityIndicator } from 'react-native';

import { api, useSession } from '../features/auth/api';
import { Login } from '../features/auth/login';
import { claimFirstOpen, isWaitOver, ongoingId, textOf } from '../features/call-recovery/screen';
import { useRecovery } from '../features/call-recovery/useRecovery';
import { MainBar } from '../features/entry/main-bar';
import { findUnpaidTrip } from '../features/pay/unpaid';
import { PATHS } from '../features/ride-request/handoff';

export default function Home() {
  const { tokens, session } = useSession();
  return tokens ? <Main key={session} session={session} /> : <Login />;
}

/** 진행 중인 호출이 있으면 새 신청 대신 그 호출로 가는 길을 보여 준다. 앱을 열고 처음 한 번은 바로 그 호출이나 내지 않은 요금을 연다. */
function Main({ session }: { session: number }) {
  const router = useRouter();
  const { view, detail, isLoading, reload } = useRecovery(null);
  const state = { view, detail };
  const now = api.clock.now();
  const callId = ongoingId(state);
  const isOngoing = !!callId && !isWaitOver(state, now);
  const open = (id: string) => router.push({ pathname: view.stage === 'LEFT' ? '/calls/[callId]/ride' : '/calls/[callId]', params: { callId: id } });

  useEffect(() => {
    if (callId && isOngoing && claimFirstOpen(session)) open(callId);
  }, [callId, isOngoing]);

  const isFree = view.stage === 'NONE';
  useFocusEffect(
    useCallback(() => {
      if (!isFree || !claimFirstOpen(session)) return;
      let isHere = true;
      void findUnpaidTrip(api.inSession(session)).then((tripId) => {
        if (isHere && tripId) router.push({ pathname: '/me/trips/[tripId]', params: { tripId } });
      }, () => {});
      return () => {
        isHere = false;
      };
    }, [isFree, session, router]),
  );

  const { title, note } = textOf(state, now);
  const isChecking = view.stage === 'IDLE' || view.stage === 'LOADING';
  const isUnknown = view.stage === 'FAILED' || view.stage === 'RECHECK' || view.stage === 'UNAVAILABLE' || view.stage === 'INVALID';
  const knownId = callId ?? (view.stage === 'FAILED' || view.stage === 'RECHECK' ? view.callId : null);
  return (
    <Screen title={isOngoing ? '진행 중인 호출이 있어요' : '로그인했어요'} footer={<Button kind="soft" title="내 정보" onPress={() => router.push('/me')} />}
      bar={<MainBar active="택시 호출" pickupId={view.stage === 'PICKUP' ? view.callId : null} />}>
      {isChecking ? <ActivityIndicator color={color.primary} accessibilityLabel="진행 중인 호출을 확인하는 중" /> : null}
      {isChecking || view.stage === 'NONE' ? null : <Note title={title}>{note}</Note>}
      {knownId ? <Button title="호출 보기" onPress={() => open(knownId)} /> : null}
      {isUnknown ? <Button kind="soft" title="다시 불러오기" busy={isLoading} onPress={reload} /> : null}
      {/* 진행 중인 호출이 있는지 모를 때도 신청은 막지 않는다. 있으면 서버가 거절한다 */}
      {view.stage === 'NONE' || (isUnknown && !knownId) ? <Button title="택시 부르기" onPress={() => router.push(PATHS.route)} /> : null}
    </Screen>
  );
}
