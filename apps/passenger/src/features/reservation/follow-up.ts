/** 배차에 실패한 예약에서 이어 가는 후속 한 건. 재예약이든 즉시 호출이든 서버가 먼저 받은 하나만 남는다. */
import type { FollowUp, Reservation } from './api';
import { fillAddress } from './reservation.ts';

/** 기획에 혼자 부르는 호출의 대기 한도가 없어 기본 동승 조건과 같은 10분을 쓴다. */
const WAIT_MINUTES = 10;

/** 서버는 기사를 찾지 못해 끝난 예약만 즉시 호출로 이어 준다. 취소한 예약은 다시 예약만 한다. */
export const canCallNow = ({ status }: Pick<Reservation, 'status'>) =>
    status === 'UNMATCHED';

/** 실패한 예약과 같은 길을 지금 혼자(우리 일행끼리) 부르는 POST /customer/calls의 본문. */
export const buildCallNow = (
    old: Reservation,
    methodId: string,
    readyAt: string,
) => ({
    mode: 'SOLO' as const,
    origin: fillAddress(old.origin),
    destination: fillAddress(old.destination),
    ...(old.via && { via: fillAddress(old.via) }),
    taxi_type: old.taxi_type,
    headcount: old.headcount,
    ready_at: readyAt,
    wait_limit_minutes: WAIT_MINUTES,
    payment_type: 'CARD' as const,
    method_id: methodId,
    parent_call_id: old.call_id,
});

/**
 * 서버가 남긴 후속을 여는 주소. 내가 보낸 것과 다를 수 있으므로 늘 답을 보고 정한다.
 * wantedAt은 예약하려던 시각이고 즉시 호출이면 null이다. 다른 신청이 먼저였으면 예약 화면에서 알린다.
 */
export function followUpHref(found: FollowUp, wantedAt: string | null) {
    if (!found.reservation_id)
        return {
            pathname: '/calls/[callId]' as const,
            params: { callId: found.call_id },
        };
    const isMine =
        !!wantedAt &&
        !!found.scheduled_at &&
        Date.parse(found.scheduled_at) === Date.parse(wantedAt);
    return {
        pathname: '/me/reservations/[reservationId]' as const,
        params: {
            reservationId: found.reservation_id,
            ...(isMine ? null : { isEarlier: '1' }),
        },
    };
}
