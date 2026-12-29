import { Button, Note, Rows, koreaTime } from '@moata/shared';

import { refresh, send, type Consent, type Latest } from './conversion';

/** 승인된 형식으로 만든 비교 줄과 그것이 설명하는 견적. */
export type Comparison = { quoteId: string; rows: [string, string][] };
type Props = {
  consent: Consent; call: Latest | null; now: number | null; comparison: Comparison | null;
  /** onAgree가 준 값. 동의할 때 본 비교 내용이다. */
  agreed: string | null;
  onAgree: (seen: string) => void; onSend: () => void; onRecheck: () => void;
};

const isFilled = (text: unknown) => typeof text === 'string' && !!text.trim();

/** 전환 견적의 비교와 직접 동의. 비교 내용을 보여 주지 못하면 실행 버튼을 내지 않는다. */
export function ConversionPanel({ consent, call, now, comparison, agreed, onAgree, onSend, onRecheck }: Props) {
  const ask = (title: string) => <><Note title={title} /><Button kind="soft" title="다시 확인" onPress={onRecheck} /></>;

  if (!consent.quote) return null;
  if (consent.phase === 'SENDING') return <Button title="이 방식으로 전환하기" busy onPress={onSend} />;
  if (consent.phase === 'RECHECK') return ask('전환 결과를 확인하지 못했어요');
  if (consent.phase === 'DONE') return <Note title="방식을 전환했어요" />;
  if (refresh(consent, call, now).phase === 'IDLE') return ask('견적을 다시 확인해 주세요');
  const { id, headcount, expiresAt } = consent.quote;
  if (comparison?.quoteId !== id || !comparison.rows.length || !comparison.rows.every(([name, value]) => isFilled(name) && isFilled(value))) {
    return ask('비교 내용을 확인할 수 없어 전환할 수 없어요');
  }
  const seen = JSON.stringify(comparison.rows);
  if (consent.phase === 'AGREED' && agreed !== seen) return ask('비교 내용이 바뀌었어요. 다시 확인해 주세요');

  return <>
    <Rows items={[...comparison.rows, ['인원', headcount + '명'], ['견적 기한', koreaTime(expiresAt)]]} />
    {consent.phase === 'SHOWN' && <Button title="이 조건에 동의하기" onPress={() => onAgree(seen)} />}
    {send(consent, call, now) && <Button title="이 방식으로 전환하기" onPress={onSend} />}
  </>;
}
