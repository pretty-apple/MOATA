import { Button, color, Failure, Screen } from '@moata/shared';
import { Redirect, useRouter } from 'expo-router';
import type { ReactNode } from 'react';
import { ActivityIndicator } from 'react-native';

import { partyOf } from './offer';
import { useOffer } from './watch';

type Props = { callId: string; tripId: string; children: (participantIds: string[]) => ReactNode };

/** 배정 카드에서 연 승차 확인. 지금 운행에 그 일행이 있는 동안만 열어, 취소되거나 계정이 바뀌면 입력하던 것과 연락 수단이 함께 사라진다. */
export function AssignedCall({ callId, tripId, children }: Props) {
  const router = useRouter();
  const { current, error } = useOffer();
  if (!current)
    return (
      <Screen label="승차 확인" title="배차를 확인하고 있어요" footer={<Button title="홈으로" onPress={() => router.dismissTo('/')} />}>
        {error ? <Failure>{error}</Failure> : <ActivityIndicator color={color.primary} accessibilityLabel="배차를 확인하는 중" />}
      </Screen>
    );
  const party = partyOf(current, tripId, callId);
  return party ? children(party.passengers.map((p) => p.participant_id)) : <Redirect href="/" />;
}
