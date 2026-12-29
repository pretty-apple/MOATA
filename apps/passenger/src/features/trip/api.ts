import { api } from '../auth/api';

export type Review = {
    rating: number;
    tags: string[];
    comment: string | null;
    created_at: string;
};
export type TripDetail = {
    trip_id: string;
    trip_no: string;
    trip_status:
        | 'ASSIGNED'
        | 'IN_PROGRESS'
        | 'COMPLETED'
        | 'CANCELED'
        | 'INTERRUPTED';
    mode: 'SOLO' | 'PARTY_ONLY' | 'EXTERNAL_POOL';
    boarded_at: string | null;
    alighted_at: string | null;
    driver: { driver_id: string; display_name: string; rating: number | null };
    vehicle: {
        plate_number: string;
        model: string | null;
        taxi_type: 'MEDIUM' | 'LARGE' | 'DELUXE';
        color: string | null;
    };
    order_id: string | null; // 아래 요금 칸은 정산이 끝나야 생긴다
    share_id: string | null;
    solo_fare_estimate_krw: number | null;
    party_final_fare_krw: number | null;
    my_share_amount_krw: number | null;
    my_paid_amount_krw: number;
    review: Review | null;
};
export type ReviewCreateRequest = {
    rating: number;
    tags: string[];
    comment: string | null;
};

const pathOf = (tripId: string) =>
    `/customer/trips/${encodeURIComponent(tripId)}`;

export function getTrip(tripId: string): Promise<TripDetail> {
    return api.request<TripDetail>('GET', pathOf(tripId));
}

/** 한 운행에 한 번만 받는다. 결제하기 전이면 409. */
export async function createReview(
    tripId: string,
    body: ReviewCreateRequest,
): Promise<void> {
    await api.request('POST', `${pathOf(tripId)}/reviews`, { body });
}
