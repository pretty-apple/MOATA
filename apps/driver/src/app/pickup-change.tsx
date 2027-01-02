import { Button, color, Failure, Hero, koreaTime, LinkRow, Note, Pair, Rows, Screen, size, Stops, Text, useSecondsLeft, useTask } from '@moata/shared';
import { Redirect, useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useRef } from 'react';
import { StyleSheet, View } from 'react-native';

import { api } from '../features/auth/api';
import { MainBar } from '../features/entry/main-bar';
import { canAnswer, consentText, isDropped, withRo, type End } from '../features/offer/change';
import { openTrip } from '../features/offer/entry';
import { useChange } from '../features/offer/watch';
import { standingOf } from '../features/shift/controls';
import { useDuty } from '../features/shift/provider';
import { EndShift } from '../features/shift/settings';

const ENDS: Record<End, string> = {
  CONFIRMED: '새 승차장이 확정됐어요', DECLINED: '승차장 변경을 거절했어요', CLOSED: '승차장을 바꾸지 못했어요', CANCELED: '배정이 끝났어요',
  CHECKING: '결과를 확인하고 있어요', DROPPED_DECLINED: '이 배차에서 빠졌어요', DROPPED_SILENT: '이 배차에서 빠졌어요',
};
const STANDINGS = {
  ONLINE: { icon: 'checked', title: '다시 배차를 받을 수 있어요', sub: '배차 대기 상태로 돌아갔어요' },
  OFFLINE: { icon: 'info', title: '영업이 끝났어요', sub: '지금은 배차를 받지 않아요' },
  UNKNOWN: { icon: 'info', title: '영업 상태를 확인하고 있어요', sub: '잠시만 기다려 주세요' },
} as const;

export default function PickupChange() {
  const router = useRouter();
  const { duty, state: { me, current, error } } = useDuty();
  const { change, shown, end, reply, notice } = useChange();
  const seconds = useSecondsLeft(api.clock, end ? null : shown?.respond_by);
  const opening = useTask();
  const isFocused = useRef(false);
  useFocusEffect(useCallback(() => {
    isFocused.current = true;
    return () => void (isFocused.current = false);
  }, []));
  if (!shown) return <Redirect href="/" />;

  const trip = current?.trip as { trip_id: string; is_pickup_blocked?: boolean } | null | undefined;
  const { current: before, pickup: after } = shown;
  const isConfirmed = end === 'CONFIRMED';
  const isAccepted = shown.decision === 'ACCEPTED';
  const isOpen = !end && !reply && canAnswer(shown, api.clock.now());
  const open = (id: string) => opening.run(() =>
    openTrip(duty, id, () => isFocused.current, () => router.dismissTo({ pathname: '/trip/[id]', params: { id } })));
  const kept = trip?.is_pickup_blocked ? '배정은 그대로예요.\n통제된 승차장으로 가지 말고 기다려 주세요.' : '배정은 그대로예요.\n홈에서 승차장을 확인해 주세요.';
  const detail = !end ? (isAccepted ? '확정되기 전에는 새 승차장으로 가지 마세요.' : '확정된 뒤 길 안내를 바꿔 드려요.')
    : end === 'CHECKING' ? '배정이 어떻게 됐는지 확인하는 중이에요.'
    : end === 'DROPPED_DECLINED' ? '승차장 변경을 거절했어요.' : end === 'DROPPED_SILENT' ? '시간 안에 답하지 않아 배차에서 빠졌어요.'
    : isConfirmed ? '이제 새 승차장으로 가 주세요.' : end === 'CANCELED' ? '홈에서 지금 상태를 확인해 주세요.' : kept;

  const stop = (place: typeof before) => `${place.name} ${place.bay_name}`;
  const goHome = () => router.dismissTo('/');

  if (isDropped(end)) {
    const standing = standingOf({ me, current, error });
    return (
      <Screen
        label="승차장 변경" bar={<MainBar active="운행" />}
        footer={<EndShift kind="outline" beside={<Button title={standing === 'ONLINE' ? '배차 대기로 돌아가기' : '홈으로'} onPress={goHome} />} />}>
        <View accessibilityLiveRegion="polite">
          <Text accessibilityRole="header" style={styles.title}>{ENDS[end!]}</Text>
          <Text style={styles.detail}>{detail}</Text>
        </View>
        <Failure>{error}</Failure>
        <View style={styles.part}>
          <Stops
            items={[
              { key: 'before', label: '기존', title: stop(before), right: <Text style={styles.bad}>진입 금지</Text> },
              { key: 'after', label: '변경', title: stop(after), right: <Text style={styles.answer}>{end === 'DROPPED_DECLINED' ? '거절함' : '응답 없음'}</Text> },
            ]}
          />
        </View>
        <View style={styles.part}>
          <LinkRow icon="warn" tint={color.bad} title={`${withRo(before.name)} 가지 마세요`} sub="통제 중이라 진입할 수 없어요." />
        </View>
        <View style={styles.part}><LinkRow {...STANDINGS[standing]} /></View>
      </Screen>
    );
  }

  return (
    <Screen
      label="승차장 변경 제안" bar={<MainBar active="운행" />}
      footer={end ? (
        <>
          <Failure>{opening.error}</Failure>
          {isConfirmed && trip ? <Button title="운행 화면 열기" busy={opening.busy} onPress={() => void open(trip.trip_id)} /> : null}
          <Button kind={isConfirmed ? 'outline' : 'primary'} title="홈으로" onPress={goHome} />
        </>
      ) : isAccepted ? <Note title="새 지점이 확정되기를 기다리고 있어요" /> : (
        <>
          {reply?.isUnsure ? <Note title="결과를 확인하고 있어요">답이 저장됐는지 확인하는 중이에요. 다시 누르지 않아도 돼요.</Note>
            : <Text style={styles.hint}>수락 후 새 지점 확정을 기다려 주세요.</Text>}
          <Text style={styles.hint}>거절하거나 시간 안에 답하지 않으면 이 배차에서 빠질 수 있어요.</Text>
          <Pair left={<Button kind="outline" title="거절" busy={reply?.decision === 'DECLINED'} disabled={!isOpen} onPress={() => void change.reply('DECLINED', shown)} />}>
            <Button title="변경 수락" busy={reply?.decision === 'ACCEPTED'} disabled={!isOpen} onPress={() => void change.reply('ACCEPTED', shown)} />
          </Pair>
        </>
      )}>
      {end ? null : (
        <Hero
          title={isAccepted ? '확정까지 남은 시간' : '남은 응답 시간'} sub={`${before.name} 통제로\n진입할 수 없어요.`} value={seconds === null ? '-' : `${seconds}`} unit="초"
          label={`${isAccepted ? '확정까지 남은 시간' : '남은 응답 시간'} ${seconds === null ? '확인 중' : `${seconds}초`}`}
        />
      )}
      <View accessibilityLiveRegion="polite">
        <Text accessibilityRole="header" style={styles.title}>{end ? ENDS[end] : isAccepted ? '변경을 수락했어요' : '승차장 변경을 확인해 주세요'}</Text>
        <Text style={styles.detail}>{detail}</Text>
      </View>
      {notice ? <Note title={notice} /> : null}
      <Failure>{error}</Failure>
      <View style={styles.part}>
        <Stops
          items={[
            { key: 'before', label: '기존 안내', title: stop(before), right: end && end !== 'CHECKING' ? null : <Text style={styles.bad}>진입 금지</Text> },
            {
              key: 'after', isMine: !end || isConfirmed, label: isConfirmed ? '변경 확정' : end === 'CHECKING' ? '변경 제안 · 확인 중' : end ? '변경 제안 · 바뀌지 않음' : '변경 제안 · 미확정',
              title: stop(after), right: <Text style={styles.time}>{koreaTime(shown.pickup_at)}</Text>,
            },
          ]}
        />
      </View>
      {end ? null : <Rows items={[['일행 대표 동의', consentText(shown.consent), shown.consent.waiting_count ? 'people' : 'checked']]} />}
    </Screen>
  );
}

const styles = StyleSheet.create({
  title: { fontSize: size.title, fontWeight: '800', color: color.ink },
  detail: { marginTop: 6, fontSize: size.text, lineHeight: 22, color: color.sub },
  hint: { fontSize: size.text, textAlign: 'center', color: color.sub },
  part: { paddingTop: 18, borderTopWidth: 1, borderTopColor: color.line },
  bad: { fontSize: size.body, fontWeight: '700', color: color.bad },
  answer: { fontSize: size.body, fontWeight: '700', color: color.sub },
  time: { fontSize: size.lead, fontWeight: '700', color: color.primaryText },
});
