import type { Watch } from '@moata/shared/src/deadline.ts';
import { koreaTime } from '@moata/shared/src/format.ts';

import { PATHS } from '../ride-request/handoff.ts';
import type { State, View } from './recovery.ts';

type Text = { title: string; note?: string };
type Shown = Pick<State, 'view' | 'detail'>;

const CHECK_MS = 15_000;
const RETRY_MS = 5000;
const EVERY_MS: Partial<Record<View['stage'], number>> = {
  SEARCHING: CHECK_MS, PROPOSAL: CHECK_MS, WAITING: CHECK_MS, PICKUP: CHECK_MS, RIDING: CHECK_MS, LEFT: CHECK_MS, RECHECK: RETRY_MS, FAILED: RETRY_MS,
};

const CHECKING: Text = { title: '호출을 확인하고 있어요' };
const NOT_FOUND: Text = { title: '호출을 찾을 수 없어요', note: '홈에서 진행 중인 호출을 다시 확인해 주세요.' };
const WAIT_OVER: Text = { title: '기다리는 시간이 끝났어요', note: '함께 탈 일행을 찾지 못했어요.' };
const TEXT: Record<Exclude<View['stage'], 'LEFT' | 'ENDED' | 'FAILED' | 'UNAVAILABLE'>, Text> = {
  IDLE: CHECKING,
  LOADING: CHECKING,
  INVALID: NOT_FOUND,
  NONE: { title: '진행 중인 호출이 없어요' },
  SEARCHING: { title: '같이 탈 사람을 찾고 있어요', note: '찾으면 바로 알려 드릴게요.' },
  PROPOSAL: { title: '동승 제안이 왔어요', note: '호출 보기에서 제안 내용을 확인해 주세요.' },
  WAITING: { title: '택시를 찾고 있어요', note: '아직 배차가 확정되지 않았어요.' },
  PICKUP: { title: '택시가 배정됐어요', note: '차량 번호와 승차 지점을 확인해 주세요.' },
  RIDING: { title: '택시에 타고 있어요' },
  RECHECK: { title: '호출 상태를 확인하고 있어요', note: '확인이 끝나면 바로 보여 드릴게요.' },
};
const LEFT: Record<string, Text> = {
  ALIGHTED: { title: '하차했어요', note: '일행의 이용이 끝나면 새로 신청할 수 있어요.' },
  NO_SHOW: { title: '탑승하지 않은 이용이에요', note: '일행의 이용이 끝나면 새로 신청할 수 있어요.' },
};
const ENDED: Record<string, Text> = {
  COMPLETED: { title: '이용을 마쳤어요' },
  CANCELED: { title: '취소된 호출이에요' },
  UNMATCHED: { title: '택시를 찾지 못했어요' },
  NO_SHOW: { title: '탑승하지 않아 끝난 호출이에요' },
};
/** 알림을 놓쳐도 맞도록 다시 조회할 때. 제안과 대기는 기한이 되면 바로 확인한다. */
export const watchOf = ({ view, detail }: Shown): Watch => ({
  every: EVERY_MS[view.stage] ?? null,
  deadline: view.stage === 'PROPOSAL' ? view.expiresAt : view.stage === 'SEARCHING' ? (detail?.wait_limit_at ?? null) : null,
});

/** 대기 한도가 지나 더 찾지 않는 호출. 서버는 한도가 지나도 호출을 REQUESTED로 두므로 여기서 가린다. now는 서버 시각이고 모르면 null이다. */
export const isWaitOver = ({ view, detail }: Shown, now: number | null): boolean =>
  view.stage === 'SEARCHING' && !!detail?.wait_limit_at && now !== null && Date.parse(detail.wait_limit_at) <= now;

/** 아직 이용 중이라 열어 볼 화면이 있는 호출의 ID. */
export const ongoingId = ({ view }: Pick<State, 'view'>): string | null =>
  view.stage === 'SEARCHING' || view.stage === 'PROPOSAL' || view.stage === 'WAITING' || view.stage === 'PICKUP' || view.stage === 'RIDING' || (view.stage === 'LEFT' && view.status === 'ALIGHTED') ? view.callId : null;

export function textOf(state: Shown, now: number | null): Text {
  const { view } = state;
  if (isWaitOver(state, now)) return WAIT_OVER;
  if (view.stage === 'LEFT') return LEFT[view.status] ?? LEFT.ALIGHTED;
  if (view.stage === 'ENDED') return ENDED[view.status] ?? { title: '끝난 호출이에요' };
  if (view.stage === 'UNAVAILABLE') return view.code === 'NOT_CALL_MEMBER' ? { title: '이 호출의 일행만 볼 수 있어요' } : NOT_FOUND;
  if (view.stage !== 'FAILED') return TEXT[view.stage];
  const seen = view.checkedAt === null ? '' : ` 마지막으로 확인한 시각은 ${koreaTime(new Date(view.checkedAt).toISOString())}이에요.`;
  return { title: '호출 상태를 불러오지 못했어요', note: `인터넷 연결을 확인해 주세요.${seen}` };
}

type Ongoing = { call: { call_id: string }; my_ride: { status: string } | null };

export function callTabHref(current: Ongoing | null) {
  if (!current) return PATHS.route;
  const isLeft = current.my_ride?.status === 'ALIGHTED' || current.my_ride?.status === 'NO_SHOW';
  return { pathname: isLeft ? '/calls/[callId]/ride' : '/calls/[callId]', params: { callId: current.call.call_id } } as const;
}

let opened: number | null = null;

/** 로그인마다 처음 한 번만 true. 앱을 열면 진행 중인 호출로 보내되, 홈으로 돌아온 사람을 다시 보내지 않는다. */
export function claimFirstOpen(session: number): boolean {
  if (opened === session) return false;
  opened = session;
  return true;
}

let lookingUp: number | null = null;

export function claimUnpaidLookup(session: number): boolean {
  if (claimFirstOpen(session)) lookingUp = session;
  return lookingUp === session;
}

export function endUnpaidLookup(session: number) {
  if (lookingUp === session) lookingUp = null;
}
