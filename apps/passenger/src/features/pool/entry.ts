import { stageOf } from '../entry/entry.ts';
import type { Place } from '../ride-request/handoff';
import type { Dispatch } from './api';
import { isBehind, routeId, type Accept, type Turn } from './state.ts';

export type CallDetail = {
  call_id: string; mode: string; state_version: number; status: string; end_reason: string | null; wait_limit_at: string | null;
  origin: Place | null; destination: Place | null; headcount: number;
};
export type CallEntry = { mode: string | null; dispatch: Dispatch; detail?: CallDetail }; // 배정된 호출은 상세를 읽지 않아 mode가 null이다
export type EntryView =
  | { type: 'CHECKING' }
  | { type: 'PICKUP' }
  | { type: 'WAITING'; stage: 'MATCHING' | 'PROPOSAL' | 'ENDED' }
  | { type: 'MATCHING'; key: string; isEnded: boolean }
  | { type: 'PROPOSAL'; key: string; proposalId: string };

type EntryReads = { dispatch: () => Promise<Dispatch>; detail: () => Promise<CallDetail> };

// 매칭 화면을 보고 있었고 배차도 같은 번호로 아직 찾는 중이다
const isSameSearch = (before: CallEntry | null | undefined, now: Dispatch): boolean =>
  before?.mode === 'EXTERNAL_POOL' && before.dispatch.dispatch_status === 'SEARCHING' && now.dispatch_status === 'SEARCHING' &&
  before.dispatch.state_version === now.state_version;

// 배정됐으면 배차만으로 정한다. 상세가 늦거나 실패해도 승차 안내를 막지 않는다
// 그 밖에는 호출 상세와 배차가 같은 호출의 가장 높은 번호일 때만 쓴다. 어긋나면 한 번만 다시 읽는다
// 배차의 번호는 상세를 요청하기 전에 기억한다. 상세가 늦거나 실패해도 앞의 제안을 거둔다
// turn.shown은 이 함수가 앞서 돌려준 값이다
export async function readEntry(read: EntryReads, accept: Accept, { isCurrent, discard, shown }: Turn): Promise<CallEntry> {
  for (let retries = 1; ; retries--) {
    const dispatch = await read.dispatch();
    const isLatest = accept(dispatch);
    if (stageOf(dispatch.dispatch_status) === 'PICKUP') {
      if (isLatest) return { mode: null, dispatch };
    } else if (isCurrent()) { // 떠났거나 로그인이 바뀌었으면 상세를 요청하지 않는다
      const detail = await read.detail().catch((e: unknown) => {
        // 번호가 그대로여도 앞의 화면이 아직 맞는지 알 수 없어 버린다. 밀려난 조회면 아무것도 버리지 않는다
        // 배차로 확인한 매칭 화면만 남긴다. 버리면 고르던 조건과 결과를 모르는 저장의 키를 잃는다. 거절이면 createLive가 버린다
        if (!isSameSearch(shown as CallEntry | null | undefined, dispatch) || !accept(dispatch)) discard();
        throw e;
      });
      if (accept(detail, dispatch)) return { mode: detail.mode, dispatch, detail };
    }
    if (retries === 0 || !isCurrent()) throw new Error('최신 호출 상태가 아니다');
  }
}

const proposalIdOf = ({ proposal }: Dispatch) => (proposal?.status === 'REP_PENDING' ? routeId(proposal.proposal_id) : null);

// top은 이 로그인에서 본 가장 높은 번호다. 더 높은 번호를 보았으면 앞의 제안과 배정은 열지 않는다
export function viewOf(entry: CallEntry | null, top: number): EntryView {
  if (!entry) return { type: 'CHECKING' };
  const { mode, dispatch } = entry;
  const stage = stageOf(dispatch.dispatch_status);
  const isOld = isBehind(dispatch, top);
  if (stage === 'PICKUP') return { type: isOld ? 'CHECKING' : 'PICKUP' };
  if (mode !== 'EXTERNAL_POOL') return { type: 'WAITING', stage };
  const proposalId = stage === 'PROPOSAL' ? proposalIdOf(dispatch) : null;
  // 제안 화면은 스스로 다시 조회하지 않는다. 번호가 바뀌면 key로 새로 열어 최신 제안을 읽게 한다
  if (proposalId) return isOld ? { type: 'CHECKING' } : { type: 'PROPOSAL', key: `${proposalId}/${dispatch.state_version}`, proposalId };
  // 매칭 화면은 낡은 내용을 스스로 가린다. 번호만 바뀌었을 때 새로 열면 고르던 조건의 안내와 초점을 잃는다
  return { type: 'MATCHING', key: `${dispatch.call_status}/${dispatch.dispatch_status}`, isEnded: stage === 'ENDED' };
}
