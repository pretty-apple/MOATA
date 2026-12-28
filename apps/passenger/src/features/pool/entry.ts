import { stageOf } from '../entry/entry.ts';
import type { Dispatch } from './api';
import { isBehind, routeId, type Accept, type Turn } from './state.ts';

export type CallDetail = { call_id: string; mode: string; state_version: number };
export type CallEntry = { mode: string | null; dispatch: Dispatch }; // 배정된 호출은 상세를 읽지 않아 mode가 null이다
export type EntryView =
  | { type: 'CHECKING' }
  | { type: 'PICKUP' }
  | { type: 'WAITING'; stage: 'MATCHING' | 'PROPOSAL' | 'ENDED' }
  | { type: 'MATCHING'; key: string; isEnded: boolean }
  | { type: 'PROPOSAL'; key: string; proposalId: string };

type EntryReads = { dispatch: () => Promise<Dispatch>; detail: () => Promise<CallDetail> };

// 배정됐으면 배차만으로 정한다. 상세가 늦거나 실패해도 승차 안내를 막지 않는다
// 그 밖에는 호출 상세와 배차가 같은 호출의 가장 높은 번호일 때만 쓴다. 어긋나면 한 번만 다시 읽는다
export async function readEntry(read: EntryReads, accept: Accept, { isCurrent }: Pick<Turn, 'isCurrent'>): Promise<CallEntry> {
  for (let retries = 1; ; retries--) {
    const dispatch = await read.dispatch();
    if (stageOf(dispatch.dispatch_status) === 'PICKUP') {
      if (accept(dispatch)) return { mode: null, dispatch };
    } else if (isCurrent()) {
      const detail = await read.detail();
      if (accept(detail, dispatch)) return { mode: detail.mode, dispatch };
    } else accept(dispatch); // 떠났거나 로그인이 바뀌었으면 상세를 요청하지 않고, 본 번호만 남긴다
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
