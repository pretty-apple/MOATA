import { changeOf } from '../offer/change.ts';
import { requestOf, type Current } from '../offer/offer.ts';
import { blockReason, type Me } from '../shift/duty.ts';

export type Alert = {
  key: string; icon: 'taxi' | 'pin' | 'info' | 'warn'; isBad?: boolean; title: string; sub?: string;
  to?: '/pickup-change' | { pathname: '/offer/[id]'; params: { id: string } };
};
type Known = { me: Me | null; current: Current | null; error: string; locationProblem: string; notice: string };

/** 지금 확인할 일. 서버에 기사 알림 목록이 없어 앱이 이미 아는 것만 모은다. 급한 것이 먼저다. */
export function alertsOf({ me, current, error, locationProblem, notice }: Known): Alert[] {
  const change = changeOf(current);
  const request = requestOf(current);
  const reason = me && !me.shift ? blockReason(me) : '';
  return [
    ...(change?.decision === null ? [{ key: 'change', icon: 'pin' as const, title: '승차장 변경 제안이 왔어요', sub: `${change.current.name} → ${change.pickup.name}`, to: '/pickup-change' as const }] : []),
    ...(request && !current?.trip ? [{
      key: 'request', icon: 'taxi' as const, title: '새 배차 요청이 왔어요', sub: request.pickup.name, to: { pathname: '/offer/[id]' as const, params: { id: request.proposal_id } },
    }] : []),
    ...(notice ? [{ key: 'notice', icon: 'info' as const, title: notice }] : []),
    ...(locationProblem ? [{ key: 'location', icon: 'warn' as const, isBad: true, title: '위치를 보내지 못하고 있어요', sub: `${locationProblem} 위치가 없으면 배차를 받을 수 없어요.` }] : []),
    ...(error ? [{ key: 'error', icon: 'warn' as const, isBad: true, title: '영업 상태를 확인하지 못했어요', sub: error }] : []),
    ...(reason ? [{ key: 'blocked', icon: 'info' as const, title: '아직 영업을 시작할 수 없어요', sub: reason }] : []),
  ];
}
