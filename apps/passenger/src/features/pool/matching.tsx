import { Button, Failure, Note, Rows, Screen } from '@moata/shared';
import { ActivityIndicator } from 'react-native';

import { LimitControls, LimitRows, LoadFailure } from './controls';
import { CallSession, acceptFor, pool, useDraft, useLive, useNow, useRecheck, useReloadAt, useWrite } from './session';
import {
  canEditMatching, isMatchingOver, isWaitOpen, matchingChanges, matchingDeadline, matchingStatusOf, minutesText, ongoingProposal, readLatestMatching, routeId,
  secondsLeft, secondsSince,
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
  const live = useLive((turn) => readLatestMatching(() => pool.readMatching(callId), acceptFor(callId), turn));
  const { seen, failure, busy, isReady, load, current, drop } = live;
  const { notify, refresh } = useRecheck(onChange, live);
  const [draft, setDraft] = useDraft(seen?.value.preferences ?? null, failure);
  const saving = useWrite(load, () => {
    drop();
    setDraft({});
  }, draft, notify);
  useReloadAt(seen && matchingDeadline(seen), now, callId, live, notify);

  const matching = seen?.value;
  const passed = seen ? secondsSince(seen.at, now) : 0;
  const left = matching ? secondsLeft(matching.remaining_seconds, passed) : null;
  const isOver = !!matching && isMatchingOver(matching);
  const isWaitOver = !isOver && left === 0 && matching?.matching_status === 'SEARCHING' && !ongoingProposal(matching);

  const save = () => {
    const fresh = current();
    if (!fresh) return;
    const { value, at } = fresh;
    const changes = matchingChanges(value, callId, draft, secondsSince(at, Date.now()));
    if (!changes) return;
    void saving.write([value.state_version, changes], (key) => pool.changeMatching(callId, value.state_version, changes, key), () => setDraft({}));
  };
  const canEdit = !!matching && canEditMatching(matching, callId, passed);
  const canSave = canEdit && isReady && !!matchingChanges(matching, callId, draft, passed);
  const [title, detail] = STATUS[matching ? matchingStatusOf(matching) : ''] ?? UNKNOWN;
  const isAnswerable = !isOver && matching?.proposal?.status === 'REP_PENDING';

  return (
    <Screen title="동승 매칭" footer={canEdit ? <Button title="조건 바꾸기" busy={saving.busy} disabled={!canSave} onPress={save} /> : null}>
      <LoadFailure failure={failure} busy={busy} onRetry={refresh} />
      {matching ? (
        <>
          <Note title={isWaitOver ? '기다리는 시간이 끝났는지 확인하고 있어요' : title}>{isWaitOver ? undefined : detail}</Note>
          {isAnswerable ? <Button title="제안 보기" busy={busy} onPress={refresh} /> : null}
          {isOver ? null : (
            <Rows
              items={[
                ['기다린 시간', minutesText(matching.elapsed_seconds + passed)],
                ['남은 시간', left === 0 ? '끝남' : minutesText(left)],
              ]}
            />
          )}
          {canEdit ? (
            <LimitControls
              saved={matching.preferences} draft={draft} disabled={saving.busy || !!failure} onChange={setDraft}
              isOpen={(name, value) => name !== 'wait_limit_minutes' || isWaitOpen(value, matching.elapsed_seconds + passed)}
            />
          ) : (
            <LimitRows saved={matching.preferences} />
          )}
          {matching.is_representative || isOver ? null : <Note title="조건은 일행의 대표만 바꿀 수 있어요" />}
          {!isOver && !failure ? <Button kind="soft" title="새로고침" busy={busy} onPress={refresh} /> : null}
        </>
      ) : busy ? (
        <ActivityIndicator accessibilityLabel="불러오는 중" />
      ) : null}
      <Failure>{saving.error}</Failure>
    </Screen>
  );
}
