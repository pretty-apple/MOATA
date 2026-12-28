import { Button, Failure, Note, Rows, Screen } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { ActivityIndicator } from 'react-native';

import { LimitControls, LimitRows, LoadFailure } from '../../../features/pool/controls';
import { PoolSession, acceptFor, pool, useDraft, useLive, useNow, useReloadAt, useWrite } from '../../../features/pool/session';
import {
  canEditMatching, isMatchingOver, isWaitOpen, matchingChanges, matchingDeadline, matchingStatusOf, minutesText, ongoingProposal, readLatestMatching, routeId,
  secondsLeft, secondsSince,
} from '../../../features/pool/state';

const STATUS: Record<string, [string, string?]> = {
  SEARCHING: ['함께 탈 일행을 찾고 있어요'],
  PROPOSED: ['함께 탈 일행을 찾았어요', '제안을 확인해 주세요.'],
  DISPATCHING: ['기사님을 찾고 있어요', '아직 배차가 확정되지 않았어요.'],
  MATCHED: ['배차 상태를 확인하고 있어요', '차량이 정해졌는지는 제안에서 볼 수 있어요.'],
  PROVISIONAL: ['차량을 임시로 확보했어요', '아직 배차가 확정되지 않았어요.'],
  WAIT_EXPIRED: ['기다리는 시간이 끝났어요', '함께 탈 일행을 찾지 못했어요.'],
  COMPLETED: ['이용이 완료됐어요'],
  ENDED: ['끝난 호출이에요'],
};
const UNKNOWN: [string, string?] = ['매칭 상태를 확인하고 있어요'];

export default function MatchingScreen() {
  const params = useLocalSearchParams<{ callId?: string | string[] }>();
  const router = useRouter();
  const callId = routeId(params.callId);
  return (
    <PoolSession id={JSON.stringify(params.callId)}>
      {callId ? (
        <MatchingStatus callId={callId} />
      ) : (
        <Screen title="동승 매칭" onBack={() => router.replace('/')}>
          <Note title="어느 호출인지 알 수 없어요">호출 화면에서 다시 열어 주세요.</Note>
        </Screen>
      )}
    </PoolSession>
  );
}

function MatchingStatus({ callId }: { callId: string }) {
  const router = useRouter();
  const now = useNow();
  const { seen, failure, busy, isReady, load, current, drop } = useLive((turn) =>
    readLatestMatching(() => pool.readMatching(callId), acceptFor(callId), turn),
  );
  const [draft, setDraft] = useDraft(seen?.value.preferences ?? null, failure);
  const saving = useWrite(load, () => {
    drop();
    setDraft({});
  }, draft);
  useReloadAt(seen && matchingDeadline(seen), now, load);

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
    if (!changes) return void load();
    void saving.write([value.state_version, changes], (key) => pool.changeMatching(callId, value.state_version, changes, key), () => setDraft({}));
  };
  const canEdit = !!matching && canEditMatching(matching, callId, passed);
  const canSave = canEdit && isReady && !!matchingChanges(matching, callId, draft, passed);
  const [title, detail] = STATUS[matching ? matchingStatusOf(matching) : ''] ?? UNKNOWN;
  const proposalId = !isOver && matching?.proposal && matching.proposal.status !== 'CLOSED' ? routeId(matching.proposal.proposal_id) : null;

  return (
    <Screen
      title="동승 매칭" onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))}
      footer={canEdit ? <Button title="조건 바꾸기" busy={saving.busy} disabled={!canSave} onPress={save} /> : null}>
      <LoadFailure failure={failure} busy={busy} onRetry={load} />
      {matching ? (
        <>
          <Note title={isWaitOver ? '기다리는 시간이 끝났는지 확인하고 있어요' : title}>{isWaitOver ? undefined : detail}</Note>
          {proposalId ? (
            <Button title="제안 보기" onPress={() => router.push({ pathname: '/dispatch-proposals/[proposalId]', params: { proposalId, callId } })} />
          ) : null}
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
          {!isOver && !failure ? <Button kind="soft" title="새로고침" busy={busy} onPress={load} /> : null}
        </>
      ) : busy ? (
        <ActivityIndicator accessibilityLabel="불러오는 중" />
      ) : null}
      <Failure>{saving.error}</Failure>
    </Screen>
  );
}
