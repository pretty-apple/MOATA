import { Button, Failure, Note, Rows, koreaTime, useIdempotencyKey, useSecondsLeft, useTask } from '@moata/shared';
import { View } from 'react-native';

import { api } from '../auth/api';
import type { Alternative, Changes, Offer } from './actions';
import { respond } from './changes';

const minutes = (seconds: number) => `${Math.ceil(seconds / 60)}분`;
const won = (amount: number) => `${amount.toLocaleString('ko-KR')}원`;
const REASONS: Record<string, string> = { FARE_INCREASED: '예상 요금이 올라요', ARRIVAL_DELAYED: '도착이 늦어져요' };

type Props = { data: Changes | null; error: string; isBlocked: boolean; session: number; reload: () => Promise<void> };
export function Alternatives({ data, error, isBlocked, session, reload }: Props) {
  const [item] = data?.alternatives ?? [];
  const zones = data?.other_zones ?? [];
  if (!item && !isBlocked) return data?.is_changed ? <Note title="승차장이 바뀌었어요">새 승차 지점을 확인하고, 도착하면 도착을 다시 알려 주세요.</Note> : null;
  return (
    <View style={{ gap: 12 }}>
      <Failure>{error}</Failure>
      {item ? (
        <Change key={item.proposal_id} item={item} data={data!} session={session} reload={reload} />
      ) : (
        <>
          <Note title="아직 정해진 새 승차장이 없어요">새 승차장이 정해지면 바로 알려 드릴게요. 기다리기 어려우면 아래에서 취소 비용을 먼저 확인해 주세요.</Note>
          {zones.map((zone) => (
            <Rows key={zone.pickup_zone_id} items={[['참고 · 다른 승차장', zone.name], ...compare(data!.current_offer, zone)]} />
          ))}
          {zones.length ? <Note title="비교만 하는 정보예요">보기만 해서는 배정이나 마감이 바뀌지 않아요.</Note> : null}
          <Button kind="soft" title="승차장 다시 확인" onPress={() => void reload()} />
        </>
      )}
    </View>
  );
}

function compare(before: Offer | null, after: Offer): [string, string][] {
  const from = (text?: string) => (text ? `${text} → ` : '');
  return [
    ['승차 시각', from(before ? koreaTime(before.pickup_at) : '') + koreaTime(after.pickup_at)],
    ['걷는 시간', from(before?.walk_seconds == null ? '' : minutes(before.walk_seconds)) + minutes(after.walk_seconds ?? 0)],
    ['예상 요금', from(before ? won(before.estimate_krw) : '') + won(after.estimate_krw)],
  ];
}

function Change({ item, data, session, reload }: { item: Alternative; data: Changes; session: number; reload: () => Promise<void> }) {
  const task = useTask();
  const keyFor = useIdempotencyKey();
  const seconds = useSecondsLeft(api.clock, item.expires_at);
  const answer = (decision: 'ACCEPTED' | 'DECLINED') =>
    void task.run(async () => {
      try {
        await respond({ request: api.inSession(session), now: api.clock.now }, item, decision, keyFor([item.proposal_id, item.version, decision]));
      } finally {
        await reload();
      }
    });
  const isMine = item.is_consent_required && item.is_representative && !item.decision;
  const left = seconds === null ? '남은 시간을 확인하고 있어요.' : `${seconds}초 안에 정해져요.`;
  return (
    <>
      <Note title="새 승차장을 찾았어요">아직 확정 전이에요. 확정될 때까지 이동하지 마세요.</Note>
      <Rows
        items={[
          ['승차장', `${data.current ? `${data.current.name} → ` : ''}${item.pickup.name} ${item.pickup.bay_name}`],
          ...compare(item.before, { pickup_at: item.pickup_at, walk_seconds: item.walk_seconds, estimate_krw: item.party_fare_estimate_krw }),
          ['도착 후 대기', minutes(item.wait_seconds)],
          ['하차 예정', koreaTime(item.arrival_at)],
          ...(item.party_fare_cap_krw === null ? [] : [['동의한 요금 상한', won(item.party_fare_cap_krw)] as [string, string]]),
        ]}
      />
      {isMine ? (
        <>
          <Note title={`대표 동의가 필요해요 · ${seconds ?? '-'}초`}>{`${item.consent_reasons.map((reason) => REASONS[reason] ?? '조건이 바뀌어요').join(', ')}. 거절하면 이 승차장으로는 바뀌지 않아요.`}</Note>
          <Button title="변경에 동의" busy={task.busy} disabled={!seconds} onPress={() => answer('ACCEPTED')} />
          <Button kind="plain" title="거절" disabled={task.busy || !seconds} onPress={() => answer('DECLINED')} />
        </>
      ) : (
        <Note title={item.decision ? '동의했어요' : item.is_consent_required ? '일행 대표의 동의를 기다려요' : '따로 동의하지 않아도 돼요'}>{`${item.is_all_answered ? '모두 답했어요. 확정되는지 확인하고 있어요.' : '기사님과 다른 분의 답을 기다리고 있어요.'} ${left}`}</Note>
      )}
      <Failure>{task.error}</Failure>
    </>
  );
}
