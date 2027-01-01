import { api } from '../auth/api';
import type { CancelLimit } from '../pickup/actions';
import type { Place, RideRoute } from '../ride-request/handoff';

export type TaxiType = 'MEDIUM' | 'DELUXE';
export type ReservationStatus =
    | 'REQUESTED'
    | 'PROVISIONAL'
    | 'CONFIRMED'
    | 'BOARDED'
    | 'COMPLETED'
    | 'CANCELED'
    | 'UNMATCHED'
    | 'NO_SHOW';
export type Reservation = RideRoute & {
    reservation_id: string;
    call_id: string;
    status: ReservationStatus;
    scheduled_at: string;
    via: Place | null;
    taxi_type: TaxiType;
    headcount: number;
    fare_estimate_krw: number;
    booking_fee_krw: number;
};
/** 취소할 수 없는 예약이면 CancelLimit도 모두 null이다. */
export type ReservationDetail = Reservation & CancelLimit & {
    trip_id: string | null;
    leave_at: string; // 승차장까지 걸을 시간을 뺀 시각
    fail_reason: string | null;
    cancel_fee_krw: number | null; // 지금 취소하면 낼 수수료. 취소할 수 없으면 null
};
/** 신청의 답. 원호출을 이어 신청했고 즉시 호출이 먼저였으면 예약 번호와 시각이 없다. */
export type FollowUp = {
    call_id: string;
    reservation_id?: string | null;
    scheduled_at?: string | null;
};
export type ReservationPage = {
    items: Reservation[];
    page: number;
    size: number;
    total_count: number;
};
export type ReservationCreateRequest = RideRoute & {
    via: Place | null;
    scheduled_at: string;
    taxi_type: TaxiType;
    headcount: number;
    method_id: string;
    parent_call_id?: string;
};
/** 바꿀 것만 담는다. */
export type ReservationChanges = Partial<RideRoute> & { scheduled_at?: string };
export type CancellationRequest = { reason: string; confirmed_fee_krw: number };
export type FareQuery = RideRoute & {
    via: Place | null;
    scheduled_at?: string; // 없으면 지금
};
export type Fares = Partial<Record<string, number | null>>;

const PATH = '/customer/reservations';
const pathOf = (id: string) => `${PATH}/${encodeURIComponent(id)}`;

/** 예약한 시각(없으면 지금)에 떠날 때의 차종별 예상 요금. 서버도 예약과 변경 때 같은 계산을 한다. */
export async function getFares(query: FareQuery): Promise<Fares> {
    const { origin, destination, via, scheduled_at } = query;
    const params = new URLSearchParams({
        origin_lat: String(origin.lat),
        origin_lng: String(origin.lng),
        dest_lat: String(destination.lat),
        dest_lng: String(destination.lng),
        ...(via ? { via_lat: String(via.lat), via_lng: String(via.lng) } : null),
        ...(scheduled_at ? { depart_at: scheduled_at } : null),
    });
    const { options } = await api.request<{
        options: { taxi_type: string; fare_estimate_krw: number | null }[];
    }>('GET', `/customer/route-estimates?${params}`);
    return Object.fromEntries(
        options.map((one) => [one.taxi_type, one.fare_estimate_krw]),
    );
}

export function listReservations(page: number): Promise<ReservationPage> {
    return api.request<ReservationPage>('GET', `${PATH}?page=${page}`);
}

/** 한 상태의 예약을 모두 받는다. */
export async function listByStatus(
    status: ReservationStatus,
): Promise<Reservation[]> {
    const items: Reservation[] = [];
    for (let page = 1; ; page++) {
        const found = await api.request<ReservationPage>(
            'GET',
            `${PATH}?status=${status}&page=${page}&size=100`,
        );
        items.push(...found.items);
        if (page * found.size >= found.total_count) return items;
    }
}

export function getReservation(id: string): Promise<ReservationDetail> {
    return api.request<ReservationDetail>('GET', pathOf(id));
}

export function createReservation(
    body: ReservationCreateRequest,
    idempotencyKey: string,
): Promise<FollowUp> {
    return api.request<FollowUp>('POST', PATH, { body, idempotencyKey });
}

/** 기사를 찾기 전에만 바뀐다. 거절되면 예약은 그대로다. */
export function updateReservation(
    id: string,
    changes: ReservationChanges,
    confirmedFare: number,
): Promise<Reservation> {
    return api.request<Reservation>('PATCH', pathOf(id), {
        body: { ...changes, confirmed_fare_estimate_krw: confirmedFare },
    });
}

/** restricted_until은 취소가 많아 새 호출과 예약이 막혔을 때 풀리는 시각이다. */
export function cancelReservation(
    id: string,
    body: CancellationRequest,
    idempotencyKey: string,
): Promise<{ restricted_until: string | null }> {
    return api.request('POST', `${pathOf(id)}/cancellations`, {
        body,
        idempotencyKey,
    });
}
