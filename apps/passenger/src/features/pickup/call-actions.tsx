import { Amount, ApiError, Button, Check, Failure, Heading, Note, Rows, koreaTime, useIdempotencyKey, useSecondsLeft, useTask } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { useFocusEffect, useNavigationContainerRef, useRouter } from 'expo-router';
import { useCallback, useLayoutEffect, useRef, useState } from 'react';

import { api, useSession } from '../auth/api';
import { detailPath } from '../call-recovery/recovery';
import { available, cancellation, deadlineOf, decisions, isRestricted, isShowing, limitRows, reasons, recoveryBody, stale, type Decision, type Estimate, type Snapshot } from './actions';
import { RematchPanel, type Progress } from './rematch-panel';
import { createRematchChoices, isRefused, rematchBody, type Offer } from './rematch-return';

/** 로그인마다 하나인 재탐색 선택. 승차 화면도 이것으로 이전 운행을 숨긴다. */
export const rematchOf = createRematchChoices(randomUUID);
const money = (n: number | null) => n == null ? '확인 중' : n.toLocaleString('ko-KR') + '원';
const amount = (n: number | null) => n == null ? { value: '확인 중' } : { value: n.toLocaleString('ko-KR'), unit: '원' };
/** 취소 버튼이 있는 화면. 취소하면 승차 안내가 호출 화면으로 바뀔 수 있다. */
const SCREENS = ['calls/[callId]/index', 'calls/[callId]/pickup'];
type Panel = { call: Snapshot; estimate: Estimate } | Offer;
type CancelEstimate = Estimate & Pick<Snapshot, 'call_id' | 'state_version' | 'trip_id'>;
/**
 * version은 화면이 확인한 배정의 호출 버전이다. 선택지 응답의 버전으로 대신하지 않는다. 없으면 재탐색을 보낼 수 없다.
 * 미결을 붙잡은 화면의 version은 보낸 때의 것이라 멈춰 있다. 그 뒤에 본 버전은 latestVersion으로 읽는다.
 */
type Props = { callId: string; tripId?: string; version?: number; latestVersion?: () => number; unassignedVersion?: number; onChange?: () => void; canNavigate?: () => boolean };

export function CallActions(props: Props) {
  const { session, tokens } = useSession();
  const path = detailPath(props.callId);
  return tokens && path ? <Actions {...props} key={JSON.stringify([session, path, props.tripId])} session={session} path={path} /> : null;
}

function Actions({ callId, tripId, version, latestVersion, unassignedVersion, path, session, onChange, canNavigate }: Props & { session: number; path: string }) {
  const router = useRouter();
  const root = useNavigationContainerRef();
  const request = api.inSession(session);
  const rematches = rematchOf(session);
  const shown = { callId, tripId: tripId ?? '', version: version ?? -1 };
  const latest = useRef(shown); // 토큰을 갱신하는 사이 배정이 바뀌었는지 본다
  latest.current = shown;
  // 운행이 바뀌면 key가 달라져 이 화면은 내려가고 latest는 마지막 배정에 멈춘다. 떠 있고 초점이 있는지는 따로 본다
  const isMounted = useRef(false);
  const isFocused = useRef(false);
  useLayoutEffect(() => { // useFocusEffect의 정리는 화면이 내려간 뒤 늦게 돌 수 있다
    isMounted.current = true;
    return () => void (isMounted.current = false);
  }, []);
  useFocusEffect(useCallback(() => {
    isFocused.current = true;
    return () => void (isFocused.current = false);
  }, []));
  const task = useTask();
  const key = useIdempotencyKey();
  const [opened, show] = useState<Panel>();
  const [reason, select] = useState<keyof typeof reasons>();
  const [choice, choose] = useState<Decision>();
  const [notice, tell] = useState('');
  /** 이 운행에 남은 재탐색의 단계. 이전 배정을 숨기며 화면이 새로 열려도 미결 안내와 재확인을 이어 간다. */
  const resumed = (): Progress => {
    const held = rematches.heldOf(callId);
    if (!held || held.command.tripId !== tripId) return { step: 'CHOOSING' };
    return held.status === 'DONE' ? { step: 'ACCEPTED', view: { stage: 'RECHECK', callId } } : { step: 'UNKNOWN' };
  };
  const [reported, report] = useState<Progress>(resumed());
  /** 이 운행의 재탐색이 접수됐는지. 다시 들어오기 전의 화면이 보낸 요청이 성공해도 따라간다. */
  const isAccepted = () => resumed().step === 'ACCEPTED';
  const [isDone, follow] = useState(isAccepted());
  useLayoutEffect(() => { // rematches와 운행은 key가 같은 동안 바뀌지 않는다
    const sync = () => follow(isAccepted());
    sync();
    return rematches.subscribeDone(sync);
  }, []);
  // 접수된 뒤에는 늦게 끝난 조회가 선택 단계나 취소 비용을 다시 열지 않는다
  const progress = isDone && reported.step !== 'ACCEPTED' ? resumed() : reported;
  const panel = isDone && opened && 'estimate' in opened ? undefined : opened;
  /** 보낼 명령보다 새 버전을 이미 봤는지. */
  const isOutdated = (sent: number) => (latestVersion?.() ?? sent) > sent;
  const recovery = panel && 'options' in panel ? panel : null;
  const left = useSecondsLeft(api.clock, recovery?.decide_by);
  // 재탐색은 RematchPanel이 따로 그리고 보낸다. 여기 기한은 나머지 선택의 것이다
  const others = recovery?.options.filter(d => d !== 'REMATCH' && Object.hasOwn(decisions, d)) ?? [];
  const until = recovery && deadlineOf(recovery, 'DEPART_WITH_REMAINING');
  const isChoosing = progress.step === 'CHOOSING' || progress.step === 'SENDING';

  /** 취소한 뒤 새 호출이 막혀 있으면 홈 위에 이유와 풀리는 시각을 연다. 뒤로 가면 홈이다. 기다리다 화면을 떠났으면 열지 않는다. */
  const dismissCanceled = (restrictedUntil?: string | null) => {
    if (canNavigate?.() === false) return;
    const isHere = isShowing(root.getCurrentRoute(), SCREENS, callId); // 홈으로 가면 바뀐다
    router.dismissTo('/');
    if (isHere && isRestricted(restrictedUntil, api.clock.past())) router.push('/me/restrictions');
  };

  function load(kind: 'cancel' | 'recover') {
    void task.run(async () => {
      show(undefined);
      choose(undefined);
      select(undefined);
      tell('');
      report(resumed());
      if (kind === 'recover') {
        const options = await request<Offer>('GET', path + '/recovery-options');
        if (options.call_id !== callId || !Array.isArray(options.options)) stale();
        if (isAccepted()) return; // 읽는 사이 접수됐다
        // 미결이 풀렸거나 선택지가 보던 배정과 다르면 배정부터 다시 읽는다
        const isSettled = rematches.settle(options);
        const now = latest.current;
        if (isSettled || options.trip_id !== now.tripId || options.state_version !== now.version) onChange?.();
        report({ step: 'CHOOSING' });
        if (!options.options.some(d => Object.hasOwn(decisions, d))) return tell('지금 선택할 수 있는 복구 방법이 없어요.');
        show(options);
        return;
      }
      const [call, estimate] = await Promise.all([
        request<Snapshot>('GET', path), request<CancelEstimate>('GET', path + '/cancellation-estimate'),
      ]);
      if (call.call_id !== callId || call.trip_id !== (tripId ?? null)) stale();
      if (unassignedVersion !== undefined && (
        call.state_version !== unassignedVersion || estimate.state_version !== unassignedVersion ||
        estimate.call_id !== callId || estimate.trip_id !== null
      )) {
        onChange?.();
        stale();
      }
      if (!estimate.can_cancel) return tell('지금은 취소할 수 없어요.');
      cancellation(call, tripId ?? null, estimate, 'ETC');
      show({ call, estimate });
    });
  }

  /** 접수됐다는 답만으로 화면을 옮기지 않는다. 배정이 풀렸는지는 onChange가 부른 배정 조회가 확인하고 호출 화면으로 보낸다. */
  function rematch() {
    if (!recovery) return;
    void task.run(async () => {
      if (isOutdated(recovery.state_version)) { // 미결과 그 키는 그대로 두고 다시 확인하게 한다
        show(undefined);
        report(resumed());
        stale();
      }
      const command = rematches.pick(recovery, shown, api.clock.now());
      if (!command) {
        onChange?.();
        stale();
      }
      const isRetry = rematches.isRetry(command);
      report({ step: 'SENDING' });
      try {
        const result = await request<unknown>('POST', path + '/recovery-decisions', {
          body: command.body, idempotencyKey: command.key,
          canResend: () => isMounted.current && isFocused.current && !isOutdated(command.version) && rematchBody(recovery, latest.current, api.clock.now()) !== null,
        });
        report(rematches.done(command, result) ? { step: 'ACCEPTED', view: { stage: 'RECHECK', callId } } : { step: 'UNKNOWN' });
      } catch (e) {
        if (e instanceof ApiError && isRefused(e, isRetry)) {
          rematches.rejected(command);
          report({ step: 'CHOOSING' });
          show(undefined);
        } else {
          rematches.unknown(command);
          report({ step: 'UNKNOWN' });
        }
        throw e;
      } finally {
        onChange?.();
      }
    });
  }

  /** 결과를 모르면 선택지를 다시 읽는다. 서버가 그대로면 같은 키로 다시 보낼 수 있다. */
  function recheck() {
    onChange?.();
    if (progress.step !== 'ACCEPTED') load('recover');
  }

  function confirm() {
    if (!panel) return;
    void task.run(async () => {
      try {
        if ('estimate' in panel && reason) {
          const body = cancellation(panel.call, tripId ?? null, panel.estimate, reason);
          const url = path + '/cancellations';
          const result = await request<{ call_id: string; call_status: string; restricted_until: string | null }>('POST', url, { body, idempotencyKey: key([url, body]) });
          if (result.call_id !== callId || result.call_status !== 'CANCELED') stale();
          return dismissCanceled(result.restricted_until);
        }
        if (recovery && choice) {
          const body = recoveryBody(recovery, choice, api.clock.now());
          const url = path + '/recovery-decisions';
          const result = await request<{ call_id: string; decision: Decision; call_status: string }>('POST', url, {
            body, idempotencyKey: key([url, body]), canResend: () => available(deadlineOf(recovery, choice), api.clock.now()),
          });
          if (result.call_id !== callId || result.decision !== choice) stale();
          if (result.call_status === 'CANCELED') return dismissCanceled();
          if (choice === 'DEPART_WITH_REMAINING' && tripId) rematches.overruled(callId, tripId);
          tell(choice === 'DEPART_WITH_REMAINING' ? '출발에 동의했어요. 기사님의 출발 처리를 기다려 주세요.' : '선택을 저장했어요.');
          onChange?.();
        }
      } catch (e) {
        if (e instanceof ApiError && e.code === 'RESERVATION_CANCELLATION_REQUIRED')
          return tell('시간 예약은 예약 내역에서 취소해 주세요.');
        if (e instanceof ApiError && [403, 409, 410].includes(e.status)) onChange?.();
        throw e;
      } finally {
        show(undefined);
        report(resumed());
      }
    });
  }

  return <>
    <Failure>{task.error}</Failure>
    {notice ? <Note title={notice} /> : null}
    {!panel && <>
      {unassignedVersion === undefined && isChoosing ?
        <Button kind="soft" busy={task.busy} title="동승 일행 변경 · 재배차 확인" onPress={() => load('recover')} /> : null}
      {progress.step !== 'ACCEPTED' ? <Button kind="plain" busy={task.busy} title="취소 비용 확인" onPress={() => load('cancel')} /> : null}
    </>}
    {panel && 'estimate' in panel && <>
      <Heading title="호출을 취소할까요?" />
      <Amount label="예상 취소 수수료" {...amount(panel.estimate.fee_krw)} />
      <Rows items={limitRows(panel.estimate)} />
      {(Object.keys(reasons) as (keyof typeof reasons)[]).map(r => <Check key={r} label={reasons[r]} checked={r === reason} disabled={task.busy} onChange={() => select(r)} />)}
      <Note tone="bad" title="취소하면 되돌릴 수 없어요." />
      <Button kind="danger" title={money(panel.estimate.fee_krw) + ' 확인 후 호출 취소'} busy={task.busy} disabled={!reason} onPress={confirm} />
    </>}
    {recovery && isChoosing && <>
      <Note title={recovery.situation === 'DRIVER_CANCELED' ? '기사님이 취소해 다시 찾고 있어요'
        : recovery.situation === 'PICKUP_CHANGE_FAILED' ? '통제된 승차장을 바꾸지 못했어요. 무료로 취소할 수 있어요' : '남은 일행의 탑승 방법을 선택해 주세요'}>
        {until ? koreaTime(until) + '까지 · ' + (left ?? 0) + '초 남음' : '현재 가능한 선택지만 표시해요.'}
      </Note>
      <Amount label="요금 상한" {...amount(recovery.party_fare_cap_krw)} />
      <Rows items={[['남은 인원', recovery.remaining_passenger_count + '명', 'people'], ['예상 요금', money(recovery.party_fare_estimate_krw), 'wallet']]} />
    </>}
    {(recovery || (!panel && !isChoosing)) && <RematchPanel kind={others.length ? 'soft' : 'primary'} offer={recovery} shown={shown} now={api.clock.now()} progress={progress} onPick={rematch} onRecheck={recheck} />}
    {isChoosing && others.length > 0 && <>
      {others.map(d =>
        <Check key={d} label={decisions[d]} checked={choice === d} disabled={task.busy} onChange={() => choose(d)} />)}
      <Button kind={choice === 'FREE_CANCEL' ? 'danger' : 'primary'} title={choice ? decisions[choice] + ' 확정' : '선택 확인'} busy={task.busy} disabled={!choice || !available(until, api.clock.now())} onPress={confirm} />
    </>}
    {panel && progress.step !== 'ACCEPTED' && <Button kind="plain" title="돌아가기" disabled={task.busy} onPress={() => {
      show(undefined);
      report(resumed());
    }} />}
  </>;
}
