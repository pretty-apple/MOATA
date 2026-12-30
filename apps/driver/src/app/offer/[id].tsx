import { Button, Failure, Note, Rows, Screen, koreaTime, useSecondsLeft } from '@moata/shared';
import { Redirect, useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback } from 'react';

import { api } from '../../features/auth/api';
import { canReply, requestOf } from '../../features/offer/offer';
import { useOffer } from '../../features/offer/watch';

export default function Offer() {
  const router = useRouter();
  const { id } = useLocalSearchParams<{ id: string }>();
  const { offer, me, current, notice, error, reply, entry } = useOffer();
  const asked = requestOf(current);
  const request = asked?.proposal_id === id ? asked : null;
  const isBroken = !!current?.pending_request && !asked;
  const seconds = useSecondsLeft(api.clock, request?.respond_by);
  const goHome = () => router.dismissTo('/');

  // 화면이 떠 있을 때만, 확정을 확인한 내 수락으로 한 번 이동한다.
  useFocusEffect(useCallback(() => {
    const tripId = offer.takeEntry(id);
    if (tripId) router.replace({ pathname: '/trip/[id]', params: { id: tripId } });
  }, [entry, id]));

  if (current?.trip && !offer.isEntering(id)) return <Redirect href="/" />;
  if (!request)
    return (
      <Screen label="신규 배차 제안" title={isBroken ? '요청을 다시 확인하고 있어요' : reply || !(current || error) ? '결과를 확인하고 있어요' : '지금은 응답할 요청이 없어요'} footer={<Button title="홈으로" onPress={goHome} />}>
        {notice ? <Note title={notice} /> : null}
        <Failure>{error}</Failure>
      </Screen>
    );

  const isOpen = canReply({ me, current, reply }, api.clock.now());
  const shown = { ...request, driverId: me?.driver_id, shiftId: me?.shift?.shift_id };
  return (
    <Screen
      label="신규 배차 제안" title={request.is_pickup_blocked ? '승차 지점이 막혔어요' : request.pickup.name}
      subtitle={request.is_pickup_blocked ? '지금은 수락할 수 없어요.' : `${request.pickup.bay_name} · ${request.pickup_at ? koreaTime(request.pickup_at) : '시각 확인 중'} 승차`}
      footer={
        <>
          {reply?.isUnsure ? <Note title="결과를 확인하고 있어요">답이 저장됐는지 확인하는 중이에요. 다시 누르지 않아도 돼요.</Note> : null}
          <Button title="배차 수락" busy={reply?.decision === 'ACCEPTED'} disabled={!isOpen} onPress={() => void offer.reply('ACCEPTED', undefined, shown)} />
          <Button kind="soft" title="거절" busy={reply?.decision === 'REJECTED'} disabled={!isOpen} onPress={() => void offer.reply('REJECTED', 'UNAVAILABLE', shown)} />
        </>
      }>
      <Rows
        items={[
          ['남은 시간', seconds === null ? '확인 중' : `${seconds}초`],
          ...(request.entrance_name && !request.is_pickup_blocked ? [['출입구', request.entrance_name] as [string, string]] : []),
          ['총 인원', `${request.passenger_count}명`],
          ['예상 수입', typeof request.estimated_income_krw === 'number' ? `${request.estimated_income_krw.toLocaleString('ko-KR')}원` : '확인 중'],
        ]}
      />
      <Rows
        items={[
          ...(request.via_areas ?? []).map((area): [string, string] => ['경유지', area ?? '확인 중']),
          ...request.dropoff_areas.map((area, i): [string, string] => [`하차 ${i + 1}`, area ?? '확인 중']),
        ]}
      />
      {notice ? <Note title={notice} /> : null}
      <Failure>{error}</Failure>
      {request.is_pickup_blocked ? (
        <Note title="승차 지점으로 이동하지 마세요">막힌 것이 풀리는지 계속 확인하고 있어요.</Note>
      ) : (
        <Note title="수락하면 좌석과 정차 칸을 다시 확인해요">응답 시간을 넘기면 요청이 끝나요.</Note>
      )}
    </Screen>
  );
}
