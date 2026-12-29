import { Button, Failure, Note, Rows, koreaTime } from '@moata/shared';
import { Fragment } from 'react';

import type { Option, View } from './mode-alternatives';

const NAMES: Record<Option['mode'], string> = { SOLO: '혼자 타기', PARTY_ONLY: '일행끼리 타기', EXTERNAL_POOL: '동승하기' };
/** 비교 기준인 지금 방식. 모르는 값은 null이다. */
type Current = Pick<Option, 'mode' | 'fareKrw' | 'seconds'>;
type Props = { view: View; current: Current; onOpen: (request: number, mode: Option['mode']) => void; onReload: () => void };

const isAmount = (value: number | null): value is number => value !== null && Number.isFinite(value) && value >= 0;
const fare = (won: number) => won.toLocaleString('ko-KR') + '원';
const time = (seconds: number) => '약 ' + Math.ceil(seconds / 60) + '분';

/** 읽기 전용 대안 비교. 고르면 확인 화면으로 넘어가며 여기서는 호출을 바꾸지 않는다. */
export function ModeAlternativesPanel({ view, current, onOpen, onReload }: Props) {
  const reload = <Button kind="soft" title="다시 불러오기" onPress={onReload} />;

  if (view.kind === 'IDLE') return null;
  if (view.kind === 'LOADING') return <Note title="다른 방식을 확인하고 있어요" />;
  if (view.kind === 'ERROR') return <><Failure>다른 방식을 불러오지 못했어요</Failure>{reload}</>;
  const { request } = view;
  if (view.kind === 'EMPTY' || request === undefined) return <><Note title="지금 고를 수 있는 다른 방식이 없어요" />{reload}</>;

  const known: [string, string][] = [
    ...(isAmount(current.fareKrw) ? [['예상 비용', fare(current.fareKrw)] as [string, string]] : []),
    ...(isAmount(current.seconds) ? [['예상 시간', time(current.seconds)] as [string, string]] : []),
  ];

  return <>
    <Note title={'지금 방식 · ' + NAMES[current.mode]} />
    {known.length > 0 && <Rows items={known} />}
    {view.options.map(({ mode, fareKrw, seconds, expiresAt }) => (
      <Fragment key={mode}>
        <Note title={NAMES[mode]} />
        <Rows items={[
          ['예상 비용', fareKrw === null ? '미정' : fare(fareKrw)],
          ['예상 시간', seconds === null ? '미정' : time(seconds)],
          ['선택 기한', expiresAt === null ? '미정' : koreaTime(expiresAt)],
        ]} />
        <Button kind="soft" title={NAMES[mode] + ' 확인하기'} onPress={() => onOpen(request, mode)} />
      </Fragment>
    ))}
  </>;
}
