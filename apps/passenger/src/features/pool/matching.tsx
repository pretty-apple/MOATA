import { Button, Failure, Note, Rows, Screen } from '@moata/shared';
import { ActivityIndicator } from 'react-native';

import { LimitControls, LimitRows, LoadFailure } from './controls';
import { CallSession, useMatching, useNow, useReloadAt } from './session';
import {
  TEXT, canEditMatching, isMatchingOver, isWaitOpen, matchingChanges, matchingDeadline, matchingStatusOf, minutesText, ongoingProposal, routeId, secondsLeft,
  secondsSince,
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

type Props = { callId: string; onChange: () => void };

export function MatchingScreen({ callId, onChange }: Props) {
  return (
    <CallSession id={JSON.stringify(callId)}>
      {routeId(callId) ? (
        <MatchingStatus callId={callId} onChange={onChange} />
      ) : (
        <Screen title="동승 매칭">
          <Note title="어느 호출인지 알 수 없어요">호출 화면에서 다시 열어 주세요.</Note>
        </Screen>
      )}
    </CallSession>
  );
}

function MatchingStatus({ callId, onChange }: Props) {
  const now = useNow();
  const live = useMatching(callId, onChange);
  const { seen, failure, busy, isReady, isOutdated, draft, edit, save, isSaving, error, notify, refresh } = live;
  useReloadAt(seen && !isOutdated ? matchingDeadline(seen) : null, now, callId, live, notify);

  // 더 높은 번호를 보았으면 앞의 내용을 보여 주지 않는다
  const matching = isOutdated ? undefined : seen?.value;
  const passed = seen ? secondsSince(seen.at, now) : 0;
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
    <Screen title="동승 매칭" footer={hasSave ? <Button title="조건 바꾸기" busy={isSaving} disabled={!canSave} onPress={save} /> : null}>
      <LoadFailure failure={failure} busy={busy} onRetry={refresh} />
      {seen ? (
        <>
          <Note title={title}>{detail}</Note>
          {isAnswerable ? <Button title="제안 보기" busy={busy} onPress={refresh} /> : null}
          {!matching || isOver ? null : (
            <Rows
              items={[
                ['기다린 시간', minutesText(matching.elapsed_seconds + passed)],
                ['남은 시간', left === 0 ? '끝남' : minutesText(left)],
              ]}
            />
          )}
          {canEdit && draft.isDropped ? <Note title="조건을 다시 골라 주세요">그사이 호출 상태가 바뀌어 고른 조건을 지웠어요.</Note> : null}
          {!matching ? null : canEdit ? (
            <LimitControls
              saved={matching.preferences} draft={draft.changes} disabled={isSaving || !isReady} onChange={edit}
              isOpen={(name, value) => name !== 'wait_limit_minutes' || isWaitOpen(value, matching.elapsed_seconds + passed)}
            />
          ) : (
            <LimitRows saved={matching.preferences} />
          )}
          {!matching || matching.is_representative || isOver ? null : <Note title="조건은 일행의 대표만 바꿀 수 있어요" />}
          {!isOver && !failure ? <Button kind="soft" title={isOutdated ? TEXT.reload : '새로고침'} busy={busy} onPress={refresh} /> : null}
        </>
      ) : busy ? (
        <ActivityIndicator accessibilityLabel="불러오는 중" />
      ) : null}
      <Failure>{error}</Failure>
    </Screen>
  );
}
