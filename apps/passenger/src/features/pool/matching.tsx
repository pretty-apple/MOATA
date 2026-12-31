import { Amount, Button, Check, Failure, Heading, Note, Rows, Screen, useSecondsLeft } from '@moata/shared';
import { Fragment, useEffect, useState, useSyncExternalStore } from 'react';
import { ActivityIndicator } from 'react-native';

import { api } from '../auth/api';
import type { TargetMode } from './api';
import { comparisonRows, deadlineText, routeText, type Comparison } from './comparison';
import { LimitControls, LimitRows, LoadFailure } from './controls';
import { CAN_SUBMIT, MODE_TEXT, type Conversion } from './conversion';
import { CallSession, useMatching, useNow, useReloadAt } from './session';
import {
  TEXT, canEditMatching, isMatchingOver, isWaitOpen, matchingChanges, matchingDeadline, matchingStatusOf, minutesText, ongoingProposal, routeId, secondsLeft,
  secondsSince, won,
} from './state';

const STATUS: Record<string, [string, string?]> = {
  SEARCHING: ['함께 탈 일행을 찾고 있어요'],
  PROPOSED: ['함께 탈 일행을 찾았어요', '제안을 확인해 주세요.'],
  DISPATCHING: ['기사님을 찾고 있어요', '아직 배차가 확정되지 않았어요.'],
  MATCHED: ['배차 상태를 확인하고 있어요'],
  PROVISIONAL: ['차량을 임시로 확보했어요', '아직 배차가 확정되지 않았어요.'],
  WAIT_EXPIRED: ['기다리는 시간이 끝났어요', '함께 탈 일행을 찾지 못했어요.'],
  COMPLETED: ['이용이 완료됐어요'],
  ENDED: ['끝난 호출이에요'],
};
const UNKNOWN: [string, string?] = ['매칭 상태를 확인하고 있어요'];
const WAIT_OVER: [string, string?] = ['기다리는 시간이 끝났는지 확인하고 있어요'];
const OUTDATED: [string, string?] = ['매칭 상태가 바뀌었어요', '다시 불러와 최신 내용을 확인해 주세요.'];

type Props = { callId: string; onChange: () => void; conversion: Conversion };

export function MatchingScreen({ callId, onChange, conversion }: Props) {
  return (
    <CallSession id={JSON.stringify(callId)}>
      {routeId(callId) ? (
        <MatchingStatus callId={callId} onChange={onChange} conversion={conversion} />
      ) : (
        <Screen title="동승 매칭">
          <Note title="어느 호출인지 알 수 없어요">호출 화면에서 다시 열어 주세요.</Note>
        </Screen>
      )}
    </CallSession>
  );
}

type PanelProps = { conversion: Conversion; basis: object | null; version: number | null; waitLimitAt: string | null; disabled: boolean };

// basis는 화면이 받은 매칭 조회 한 번이다. 순번과 마감이 그대로여도 새로 조회했으면 다시 따라간다
// version은 지금 방식을 바꿀 수 있는 호출의 순번이다. 바꿀 수 없으면 null이고, 결과를 모르는 전환을 다시 묻는 것만 남긴다
// 누를 때는 이번에 그린 상태와 견적, 비교를 함께 넘겨, 그사이 바뀐 내용에 대신 답하지 않게 한다
function ConversionPanel({ conversion, basis, version, waitLimitAt, disabled }: PanelProps) {
  const state = useSyncExternalStore(conversion.subscribe, conversion.get);
  const { quote, isAgreed, isExpired, isUnconfirmed, busy, notice, error, comparison } = state;
  const estimate = quote?.estimate;
  const compared = comparison.type === 'READY' || comparison.type === 'EMPTY' ? comparison.value : null;
  const isComparing = comparison.type === 'LOADING';
  const until = quote?.endsAt ?? compared?.endsAt;
  const left = useSecondsLeft(api.clock, until) ?? 0;
  const isOver = isExpired || !(left > 0);
  // 제안이나 배정이 와서 화면이 바뀌면 앞의 견적과 비교, 동의를 거둔다
  useEffect(() => {
    conversion.follow(version, waitLimitAt);
    return () => conversion.follow(null);
  }, [conversion, basis, version, waitLimitAt]);
  // 끝났는지는 conversion이 정한다. 끝나지 않았으면 아무것도 바꾸지 않는다
  useEffect(() => {
    if (until) conversion.expire();
  }, [conversion, state, until, left]);

  if (isUnconfirmed) {
    return (
      <>
        <Note title="호출 방식을 바꿨는지 확인하고 있어요">결과를 확인하기 전에는 다시 바꿀 수 없어요.</Note>
        <Failure>{error}</Failure>
        <Button kind="soft" title="결과 다시 확인" busy={busy} onPress={() => void conversion.resend(state)} />
      </>
    );
  }
  if (version === null) return null;
  return (
    <>
      {notice ? <Note title={notice} /> : null}
      <Failure>{error}</Failure>
      {!quote || !estimate ? (
        <>
          {comparison.type === 'EMPTY' ? <Note title="지금 바꿀 수 있는 방식이 없어요" /> : null}
          {compared ? (
            <ComparisonView value={compared} left={left} disabled={disabled || busy} onPick={(mode) => void conversion.pick(compared, mode, state)} />
          ) : null}
          <Failure>{comparison.type === 'ERROR' ? `호출 방식을 비교하지 못했어요. ${comparison.message}` : ''}</Failure>
          {conversion.hasComparison ? (
            <Button
              kind="soft" title={comparison.type === 'IDLE' || isComparing ? '호출 방식 비교하기' : '다시 비교하기'} busy={isComparing}
              disabled={disabled || (busy && !isComparing)}
              onPress={() => void conversion.compare(comparison, state)}
            />
          ) : null}
          <Button
            kind="soft" title="호출 방식 변경 금액 보기" busy={busy && !isComparing} disabled={disabled || isComparing}
            onPress={() => void conversion.ask(null, state)}
          />
        </>
      ) : (
        <>
          <Rows
            items={[
              ['바꿀 방식', MODE_TEXT[estimate.target_mode]],
              ['인원', `${quote.headcount}명`],
              ['경로', routeText(estimate.route_plan_id, estimate.route_version)],
              ['호출 버전', String(quote.version)],
              ['예상 총 요금', won(estimate.total_fare_estimate_krw)],
              ['내 예상 부담', won(estimate.my_fare_estimate_krw)],
              ['상대를 기다리는 마감', deadlineText(quote.waitLimitAt)],
              ['이 금액의 기한', deadlineText(quote.endsAt)],
              ['이 금액의 유효 시간', isOver ? '끝남' : `${left}초`],
            ]}
          />
          {isOver ? <Button kind="soft" title="금액 다시 확인" busy={busy} disabled={disabled} onPress={() => void conversion.ask(quote, state)} /> : null}
          {CAN_SUBMIT ? (
            <>
              <Note title="지금 호출을 끝내고 새 호출로 이어가요">기다리는 시간은 늘어나지 않고, 잡아 둔 쿠폰과 포인트는 돌려받아요.</Note>
              <Check
                label="예상 금액과 바뀌는 방식을 확인했어요" checked={isAgreed} disabled={disabled || isOver || !conversion.canAgree()}
                onChange={(next) => conversion.agree(next, quote, state)}
              />
              <Button
                title={`${MODE_TEXT[estimate.target_mode]}로 바꾸기`} busy={busy} disabled={disabled || isOver || !conversion.canSubmit()}
                onPress={() => void conversion.submit(quote, state)}
              />
            </>
          ) : (
            <Note title="지금은 예상 금액만 볼 수 있어요">호출 방식 바꾸기는 아직 준비하고 있어요.</Note>
          )}
          <Button kind="plain" title="닫기" disabled={busy} onPress={() => conversion.close(quote, state)} />
        </>
      )}
    </>
  );
}

type ComparisonProps = { value: Comparison; left: number; disabled: boolean; onPick: (mode: TargetMode) => void };

function ComparisonView({ value, left, disabled, onPick }: ComparisonProps) {
  const { current, options, limits } = comparisonRows(value, left);
  return (
    <>
      <Rows items={current} />
      {options.map(({ mode, items }) => (
        <Fragment key={mode}>
          <Rows items={items} />
          <Button kind="soft" title={`${MODE_TEXT[mode]} 금액 확인`} disabled={disabled || left === 0} onPress={() => onPick(mode)} />
        </Fragment>
      ))}
      <Rows items={limits} />
    </>
  );
}

function MatchingStatus({ callId, onChange, conversion }: Props) {
  const compact = process.env.EXPO_PUBLIC_SUMO === '1';
  const [expanded, setExpanded] = useState(!compact);
  const now = useNow();
  const live = useMatching(callId, onChange, conversion.suspend); // 다시 조회하거나 저장하기 시작하면 보던 금액과 동의를 바로 거둔다
  const { seen, failure, busy, isReady, isOutdated, draft, edit, save, isSaving, error, notify, refresh } = live;
  useReloadAt(seen && !isOutdated ? matchingDeadline(seen) : null, now, callId, live, notify);

  // 더 높은 번호를 보았으면 앞의 내용을 보여 주지 않는다
  const matching = isOutdated ? undefined : seen?.value;
  const passed = seen ? secondsSince(seen.at, now) : 0;
  const waited = matching ? matching.elapsed_seconds + passed : 0;
  const left = matching ? secondsLeft(matching.remaining_seconds, passed) : null;
  const isOver = !!matching && isMatchingOver(matching);
  const isWaitOver = !isOver && left === 0 && matching?.matching_status === 'SEARCHING' && !ongoingProposal(matching);

  const canEdit = !!matching && canEditMatching(matching, callId, passed);
  const canSave = canEdit && isReady && !!matchingChanges(matching, callId, draft.changes, passed);
  // 새 번호를 받아 다시 그리는 사이에도 저장과 새로고침 버튼은 없애지 않는다. 없애면 웹에서 초점을 잃는다
  const hasSave = canEdit || (isOutdated && !!seen && canEditMatching(seen.value, callId, passed));
  const status = isOutdated ? OUTDATED : isWaitOver ? WAIT_OVER : (STATUS[matching ? matchingStatusOf(matching) : ''] ?? UNKNOWN);
  const [title, detail] = status;
  const isAnswerable = !isOver && matching?.proposal?.status === 'REP_PENDING';

  return (
    <Screen title={seen ? title : '동승 매칭'} subtitle={seen ? detail : undefined} footer={hasSave && expanded ? <Button title={compact ? '변경 적용' : '조건 바꾸기'} busy={isSaving} disabled={!canSave} onPress={save} /> : null}>
      <LoadFailure failure={failure} busy={busy} onRetry={refresh} />
      {seen ? (
        <>
          {isAnswerable ? <Button title="제안 보기" busy={busy} onPress={refresh} /> : null}
          {!matching || isOver ? null : (
            <>
              <Amount label="경과 시간" value={`${Math.floor(waited / 60)}분 ${waited % 60}`} unit="초" />
              <Rows items={[['남은 시간', left === 0 ? '끝남' : minutesText(left), 'clock']]} />
            </>
          )}
          {canEdit && draft.isDropped ? <Note title="조건을 다시 골라 주세요">그사이 호출 상태가 바뀌어 고른 조건을 지웠어요.</Note> : null}
          {compact && matching ? (
            <Button kind="soft" title={expanded ? '조건 접기' : canEdit ? '조건 바꾸기' : '탑승 조건 보기'}
              disabled={isSaving} onPress={() => setExpanded(value => !value)} />
          ) : matching ? <Heading title="탑승 조건" /> : null}
          {!matching || !expanded ? null : canEdit ? (
            <LimitControls
              saved={matching.preferences} draft={draft.changes} disabled={isSaving || !isReady} onChange={edit}
              isOpen={(name, value) => name !== 'wait_limit_minutes' || isWaitOpen(value, waited)}
            />
          ) : (
            <LimitRows saved={matching.preferences} />
          )}
          {!matching || matching.is_representative || isOver ? null : <Note title="조건은 일행의 대표만 바꿀 수 있어요" />}
          <ConversionPanel
            conversion={conversion} basis={seen} version={canEdit ? matching.state_version : null}
            waitLimitAt={canEdit ? matching.wait_limit_at : null} disabled={!isReady || isSaving}
          />
          {!isOver && !failure ? <Button kind="soft" title={isOutdated ? TEXT.reload : '새로고침'} busy={busy} onPress={refresh} /> : null}
        </>
      ) : busy ? (
        <ActivityIndicator accessibilityLabel="불러오는 중" />
      ) : null}
      <Failure>{error}</Failure>
    </Screen>
  );
}
