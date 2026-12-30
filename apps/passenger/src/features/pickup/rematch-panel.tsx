import { Button, Note, koreaTime } from '@moata/shared';

import type { View } from '../call-recovery/recovery';
import { rematchBody, type Offer, type Shown } from './rematch-return';

export type Progress = { step: 'CHOOSING' | 'SENDING' | 'UNKNOWN' } | { step: 'ACCEPTED'; view: View };
type Props = { offer: Offer; shown: Shown; now: number | null; progress: Progress; onPick: () => void; onRecheck: () => void };

/** 시간대가 있는 ISO 일시이고 실제 있는 날짜인지. Date.parse는 '2027'이나 2월 30일도 읽는다. */
function isTime(at: string) {
  const found = /^(\d{4}-\d\d-\d\d)T([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)$/.exec(at);
  const day = found && new Date(found[1] + 'T00:00:00Z');
  return !!day && !Number.isNaN(day.getTime()) && day.toISOString().slice(0, 10) === found[1];
}

/** 재탐색 선택과 그 뒤의 안내. 이전 배정의 차량·연락은 받지도 보이지도 않는다. */
export function RematchPanel({ offer, shown, now, progress, onPick, onRecheck }: Props) {
  const recheck = <Button kind="soft" title="배차 다시 확인" onPress={onRecheck} />;
  const ask = (title: string) => <><Note title={title} />{recheck}</>;

  if (progress.step === 'SENDING') return <Button title="택시 다시 찾기" busy onPress={onPick} />;
  if (progress.step === 'UNKNOWN') return ask('요청 결과를 확인하지 못했어요');
  if (progress.step === 'ACCEPTED') {
    const { view } = progress;
    if (view.stage === 'SEARCHING' || view.stage === 'WAITING') return <Note title="택시를 다시 찾고 있어요" />;
    if (view.stage === 'PROPOSAL' && view.proposalId.trim() && isTime(view.expiresAt) && now !== null && now < Date.parse(view.expiresAt)) return ask('새 동승 제안이 왔어요');
    if (view.stage === 'PICKUP' && view.tripId.trim() && view.tripId !== shown.tripId) return ask('새 배정이 확정됐어요');
    if (view.stage === 'FAILED') return ask('배차 상태를 불러오지 못했어요');
    if (view.stage === 'ENDED') {
      return <Note title={view.status === 'CANCELED' ? '호출이 취소됐어요' : view.status === 'UNMATCHED' ? '택시를 찾지 못했어요' : '호출이 종료됐어요'} />;
    }
    if (view.stage === 'LEFT') return <Note title="이 호출에는 함께 타지 않아요" />;
    if (view.stage === 'UNAVAILABLE') return <Note title="이 호출은 볼 수 없어요" />;
    return ask('배차 상태를 확인하고 있어요');
  }
  if (!offer.options?.includes('REMATCH')) return null;
  if (rematchBody(offer, shown, now)) {
    return <>
      {offer.decide_by && <Note title={koreaTime(offer.decide_by) + '까지 다시 찾기를 고를 수 있어요'} />}
      <Button title="택시 다시 찾기" onPress={onPick} />
    </>;
  }
  if (offer.decide_by && now === null) return ask('시각을 확인하고 있어요');
  if (offer.decide_by && now !== null && now >= Date.parse(offer.decide_by)) return ask('선택 기한이 지났어요');
  return ask('배차가 바뀌었어요');
}
