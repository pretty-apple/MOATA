import { Amount, Button, color, Failure, Heading, Hero, Note, Pair, Screen, size, Stops, Text, koreaTime, useSecondsLeft, type StopRow } from '@moata/shared';
import { Redirect, useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback } from 'react';
import { StyleSheet, View } from 'react-native';

import { api } from '../../features/auth/api';
import { MainBar } from '../../features/entry/main-bar';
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
  const blocked = request.is_pickup_blocked;
  const { pickup, entrance_name: entrance, estimated_income_krw: income } = request;
  const stops: StopRow[] = [
    ...(blocked ? [] : [{ key: 'pickup', time: request.pickup_at ? koreaTime(request.pickup_at) : '확인 중', title: pickup.name, sub: `${pickup.bay_name} 승차${entrance ? ` · ${entrance}` : ''}` }]),
    ...(request.via_areas ?? []).map((area, i) => ({ key: `via${i}`, time: '', title: area ?? '확인 중', right: <Text style={styles.sub}>경유지</Text> })),
    ...request.dropoff_areas.map((area, i) => ({ key: `drop${i}`, time: '', title: area ?? '확인 중', right: <Text style={styles.sub}>하차 {i + 1}</Text> })),
  ];
  return (
    <Screen
      label="신규 배차 제안" title={blocked ? '승차 지점이 막혔어요' : undefined} subtitle={blocked ? '지금은 수락할 수 없어요.' : undefined} bar={<MainBar active="운행" />}
      footer={
        <>
          {reply?.isUnsure ? <Note title="결과를 확인하고 있어요">답이 저장됐는지 확인하는 중이에요. 다시 누르지 않아도 돼요.</Note> : null}
          <Pair left={<Button kind="outline" title="거절" busy={reply?.decision === 'REJECTED'} disabled={!isOpen} onPress={() => void offer.reply('REJECTED', 'UNAVAILABLE', shown)} />}>
            <Button title="배차 수락" busy={reply?.decision === 'ACCEPTED'} disabled={!isOpen} onPress={() => void offer.reply('ACCEPTED', undefined, shown)} />
          </Pair>
        </>
      }>
      <Hero
        title="남은 응답 시간" sub="응답 시간을 넘기면 요청이 끝나요." value={seconds === null ? '-' : `${seconds}`} unit="초"
        label={`남은 응답 시간 ${seconds === null ? '확인 중' : `${seconds}초`}`}
      />
      {notice ? <Note title={notice} /> : null}
      <Failure>{error}</Failure>
      <View style={styles.part}>
        <Amount
          plain label="예상 수입" value={typeof income === 'number' ? income.toLocaleString('ko-KR') : '확인 중'} unit={typeof income === 'number' ? '원' : undefined}
          right={<Text style={styles.count}>총 인원 {request.passenger_count}명</Text>}
        />
      </View>
      <View style={styles.part}>
        <Heading title="예상 운행 경로" />
        <Stops items={stops} />
      </View>
      {blocked ? (
        <Note tone="bad" title="승차 지점으로 이동하지 마세요">막힌 것이 풀리는지 계속 확인하고 있어요.</Note>
      ) : (
        <Note title="수락하면 좌석과 정차 칸을 다시 확인해요" />
      )}
    </Screen>
  );
}

const styles = StyleSheet.create({
  part: { paddingTop: 18, gap: 12, borderTopWidth: 1, borderTopColor: color.line },
  count: { fontSize: size.lead, fontWeight: '700', color: color.ink },
  sub: { fontSize: size.note, color: color.sub },
});
