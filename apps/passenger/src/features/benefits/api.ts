import { api } from '../auth/api';

export type Coupon = {
    coupon_id: string;
    name: string;
    amount_krw: number;
    condition: string;
    status: 'AVAILABLE' | 'RESERVED' | 'USED' | 'EXPIRED';
    expires_at: string;
};
export type Wallet = {
    point_balance: number; // 잡아 둔 포인트는 이미 빠져 있다
    usable_point_limit: number;
    coupons: Coupon[];
};
export type HistoryEntry = {
    entry_id: string;
    kind: 'COUPON' | 'POINT';
    action: 'ISSUE' | 'RESERVE' | 'RELEASE' | 'USE' | 'RESTORE' | 'EXPIRE';
    amount: number;
    occurred_at: string;
};
export type HistoryPage = {
    items: HistoryEntry[];
    page: number;
    size: number;
    total_count: number;
};
export type Choice = { coupon_id: string | null; point_amount: number };
export type CallBenefits = Choice & {
    usable_point_limit: number; // 이 호출에 잡아 둔 포인트도 들어 있다
    is_applicable: boolean; // 앱으로 결제하는 같이 타기인지
    is_changeable: boolean; // 아직 끝나지 않은 호출인지
};

export function getWallet(): Promise<Wallet> {
    return api.request<Wallet>('GET', '/customer/me/benefits');
}

export function listHistory(page: number): Promise<HistoryPage> {
    return api.request<HistoryPage>(
        'GET',
        `/customer/me/benefits/history?page=${page}`,
    );
}

/** 첫 같이 타기 쿠폰. 지금은 이 한 가지뿐이고 한 사람이 한 번만 받는다. */
export async function createCoupon(idempotencyKey: string): Promise<void> {
    await api.request('POST', '/customer/me/coupons', {
        body: { coupon_code: 'FIRST_POOL' },
        idempotencyKey,
    });
}

const callPath = (callId: string) =>
    `/customer/calls/${encodeURIComponent(callId)}/benefits`;

export function getCallBenefits(callId: string): Promise<CallBenefits> {
    return api.request<CallBenefits>('GET', callPath(callId));
}

export async function changeCallBenefits(
    callId: string,
    body: Choice,
    idempotencyKey: string,
): Promise<void> {
    await api.request('POST', callPath(callId), { body, idempotencyKey });
}
