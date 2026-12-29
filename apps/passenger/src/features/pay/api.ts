import type {
    IssueBillingKeyRequest,
    IssueBillingKeyResponse,
} from '@portone/browser-sdk/v2';
import { randomUUID } from 'expo-crypto';

import { api } from '../auth/api';
import type { Contact } from './contact';

export type Settings = {
    provider: 'FAKE' | 'PORTONE';
    store_id: string;
    channel_key: string;
    needs_contact: boolean; // KG이니시스는 카드를 등록할 때 전화번호와 이메일을 꼭 받는다
    fake_cards: Record<string, string>;
    customer: { id: string; name: { full: string } };
};
export type Card = {
    method_id: string;
    card_company: string;
    last_four: string;
    label: string | null;
    is_default: boolean;
    is_locked: boolean; // 잠긴 카드는 고치거나 지울 수 없다
    locked_reason: 'IN_USE' | 'UNPAID' | null;
};
export type CardEdit = { label?: string | null; is_default?: true };
export type Trip = {
    call_id: string;
    trip_id: string | null; // 배차되기 전에 취소한 호출에는 없다
    trip_no: string | null;
    call_status: 'COMPLETED' | 'CANCELED' | 'UNMATCHED' | 'NO_SHOW';
    started_at: string | null;
    origin_name: string | null;
    destination_name: string | null;
    my_paid_amount_krw: number;
    share_status: 'UNPAID' | 'PAID' | 'VOIDED' | null;
    order_id: string | null;
};
export type Share = {
    share_id: string;
    mode: 'SOLO' | 'PARTY_ONLY' | 'EXTERNAL_POOL';
    payable_amount_krw: number;
    booking_fee_krw: number; // 외부 동승이면 동승 호출료다. 낼 금액에 이미 들어 있다
    is_billing_held: boolean;
};
export type Fare = Trip & { share?: Share }; // share는 아직 내지 않은 요금에만 있다
export type Payment = {
    status: 'PENDING' | 'CHECKING' | 'APPROVED' | 'FAILED';
    amount_krw: number;
    fail_reason: string | null;
};

export type PaymentResult = Payment & {
    payment_id: string;
    method_label: string | null;
    approved_at: string | null;
};
export type Attempt = PaymentResult & {
    previous_payment_id: string | null; // 카드를 바꾼 결제면 바꾸기 전 결제
    refunded_krw: number;
    refundable_krw: number;
};
export type TaskStatus =
    | 'QUEUED'
    | 'PROCESSING'
    | 'CHECKING'
    | 'SUCCEEDED'
    | 'FAILED';
export type RequestedTask = {
    task_id: string;
    kind: 'CARD_CHANGE' | 'DUPLICATE_CORRECTION';
    status: TaskStatus;
};
export type PaymentTask = Omit<RequestedTask, 'kind'> & {
    kind: RequestedTask['kind'] | 'REFUND' | 'RECHECK';
    payment_id: string;
    amount_krw: number | null;
    requested_at: string;
    completed_at: string | null;
    fail_reason: string | null;
};
export type TripReceipt = {
    share_id: string;
    order_id: string;
    status: 'UNPAID' | 'PAID' | 'VOIDED';
    payable_krw: number;
    is_billing_held: boolean;
    party_base_krw: number;
    party_cap_krw: number | null;
    party_final_krw: number;
    total_fare_krw: number;
    plate_number: string;
    started_at: string | null;
    ended_at: string | null;
    segments: {
        sequence: number;
        from_name: string;
        to_name: string;
        fare_krw: number;
        rider_count: number;
        my_krw: number | null; // 내가 타지 않은 구간은 null
    }[];
    payments: Attempt[];
    tasks: RequestedTask[];
};
export type Breakdown = {
    mode: Share['mode'];
    subtotal_krw: number;
    booking_fee_krw: number;
    cap_adjustment_krw: number;
    coupon_discount_krw: number;
    point_discount_krw: number;
    payable_amount_krw: number;
};
export type PaymentReceipt = {
    trip_no: string;
    origin_name: string;
    destination_name: string | null;
    boarded_at: string | null;
    alighted_at: string | null;
    plate_number: string;
    driver_name: string;
    paid_amount_krw: number;
    method_label: string | null;
    approved_at: string;
};
export type PartyOrder = {
    order_id: string;
    agreed_cap_krw: number | null;
    final_fare_krw: number;
    status: 'ESTIMATED' | 'FINALIZED' | 'BILLED' | 'VOIDED';
    billed_at: string | null;
};
export type PartyBreakdown = {
    segments: {
        sequence: number;
        meter_fare_krw: number;
        rider_count: number;
        party_amount_krw: number;
    }[];
    subtotal_krw: number;
    booking_fee_krw: number;
    cap_adjustment_krw: number;
    final_fare_krw: number;
};
export type PartyShare = {
    participant_id: string;
    display_name: string;
    payment_state: 'PAID' | 'CHECKING' | 'RETRY_REQUIRED' | 'UNPAID';
};
export type Adjustment = {
    kind: string;
    amount_krw: number;
    status: string;
    occurred_at: string;
};
export type TripFilter = 'ALL' | 'COMPLETED' | 'CANCELED';
export type TripPage = {
    items: Trip[];
    page: number;
    size: number;
    total_count: number;
};

type CardCreateRequest = { billing_auth_key: string };
type OnSiteReport = { on_site_paid_at: string; on_site_amount_krw: number };
type PaymentCreateRequest = {
    method_id: string | null;
    confirmed_amount_krw: number;
};

export async function listCards(): Promise<Card[]> {
    return (
        await api.request<{ items: Card[] }>('GET', '/customer/payment-methods')
    ).items;
}

export async function listFinishedTrips(): Promise<Trip[]> {
    return (
        await api.request<{ items: Trip[] }>(
            'GET',
            '/customer/trips?filter=COMPLETED',
        )
    ).items;
}

export function listTrips(filter: TripFilter, page: number): Promise<TripPage> {
    return api.request<TripPage>(
        'GET',
        `/customer/trips?filter=${filter}&page=${page}`,
    );
}

/** 내 분담금, 구간, 결제 시도. 정산되기 전에는 404다. */
export function getTripReceipt(tripId: string): Promise<TripReceipt> {
    return api.request<TripReceipt>(
        'GET',
        `/customer/trips/${encodeURIComponent(tripId)}/receipt`,
    );
}

export function getBreakdown(shareId: string): Promise<Breakdown> {
    return api.request<Breakdown>(
        'GET',
        `/customer/order-shares/${shareId}/breakdown`,
    );
}

/** 승인된 결제에만 있다. 기사 이름은 서버가 성만 보여 준다. */
export function getPaymentReceipt(paymentId: string): Promise<PaymentReceipt> {
    return api.request<PaymentReceipt>(
        'GET',
        `/customer/payments/${paymentId}/receipt`,
    );
}

/** 확인 중인 결제면 서버가 결제사에 다시 물어 결과를 갱신한 뒤 답한다. */
export function getPayment(paymentId: string): Promise<PaymentResult> {
    return api.request<PaymentResult>(
        'GET',
        `/customer/payments/${encodeURIComponent(paymentId)}`,
    );
}

/** 접수만 한다. 새 카드로 승인받은 뒤에 이전 결제가 취소된다. */
export function changeCard(
    paymentId: string,
    newMethodId: string,
    idempotencyKey: string,
): Promise<PaymentTask> {
    return api.request<PaymentTask>(
        'POST',
        `/customer/payments/${encodeURIComponent(paymentId)}/card-changes`,
        { body: { new_method_id: newMethodId }, idempotencyKey },
    );
}

/** 현장에서도 냈다는 신고. 이미 신고한 결제면 앞의 신고가 온다. */
export function reportOnSitePayment(
    paymentId: string,
    body: OnSiteReport,
    idempotencyKey: string,
): Promise<PaymentTask> {
    return api.request<PaymentTask>(
        'POST',
        `/customer/payments/${encodeURIComponent(paymentId)}/corrections`,
        { body, idempotencyKey },
    );
}

export function getPaymentTask(taskId: string): Promise<PaymentTask> {
    return api.request<PaymentTask>(
        'GET',
        `/customer/payment-tasks/${encodeURIComponent(taskId)}`,
    );
}

export function getPartyOrder(orderId: string): Promise<PartyOrder> {
    return api.request<PartyOrder>(
        'GET',
        `/customer/orders/${encodeURIComponent(orderId)}`,
    );
}

/** 구간별 우리 일행의 몫. 다른 일행의 금액은 오지 않는다. */
export function getPartyBreakdown(orderId: string): Promise<PartyBreakdown> {
    return api.request<PartyBreakdown>(
        'GET',
        `/customer/orders/${encodeURIComponent(orderId)}/fare-breakdown`,
    );
}

export async function listPartyShares(orderId: string): Promise<PartyShare[]> {
    return (
        await api.request<{ items: PartyShare[] }>(
            'GET',
            `/customer/orders/${orderId}/shares`,
        )
    ).items;
}

export async function listAdjustments(
    paymentId: string,
): Promise<Adjustment[]> {
    return (
        await api.request<{ items: Adjustment[] }>(
            'GET',
            `/customer/payments/${paymentId}/adjustments`,
        )
    ).items;
}

export function getMyShare(orderId: string): Promise<Share> {
    return api.request<Share>('GET', `/customer/orders/${orderId}/shares/me`);
}

export function getPaymentSettings(): Promise<Settings> {
    return api.request<Settings>('GET', '/customer/me/payment-settings');
}

export async function createCard(body: CardCreateRequest): Promise<void> {
    await api.request('POST', '/customer/payment-methods', {
        body,
        idempotencyKey: randomUUID(),
    });
}

/** 보낸 항목만 바뀐다. */
export async function updateCard(
    methodId: string,
    changes: CardEdit,
): Promise<void> {
    await api.request('PATCH', `/customer/payment-methods/${methodId}`, {
        body: changes,
    });
}

export async function deleteCard(methodId: string): Promise<void> {
    await api.request('DELETE', `/customer/payment-methods/${methodId}`);
}

/** 응답을 받지 못했으면 같은 키로 다시 보낸다. 그래야 두 번 결제되지 않는다. */
export function createPayment(
    shareId: string,
    body: PaymentCreateRequest,
    idempotencyKey: string,
): Promise<Payment> {
    return api.request<Payment>(
        'POST',
        `/customer/order-shares/${shareId}/payments`,
        { body, idempotencyKey },
    );
}

export type IssueCardProps = {
    settings: Settings;
    contact?: Contact;
    onDone: (billingKey: string) => void;
    onFail: (message: string) => void;
};

/** 카드 번호는 포트원 결제창에만 입력한다. 우리는 카드 대신 쓰는 빌링키만 받는다. */
export function buildIssueRequest(
    { store_id, channel_key, customer }: Settings,
    contact?: Contact,
): IssueBillingKeyRequest {
    return {
        storeId: store_id,
        channelKey: channel_key,
        billingKeyMethod: 'CARD',
        issueId: randomUUID().replaceAll('-', ''),
        issueName: '모아타 결제 카드 등록',
        customer: {
            customerId: customer.id,
            fullName: customer.name.full,
            ...contact,
        }, // 서버가 이 id로 본인 카드인지 확인한다
        // KG이니시스: 금액을 적어야 공동인증서가 필요 없는 창이 열리고, 휴대폰에서는 기간도 필수다. 창에 보이기만 하고 결제되지 않는다
        ...(contact
            ? {
                  displayAmount: 1000,
                  currency: 'KRW' as const,
                  offerPeriod: { interval: '1y' },
              }
            : {}),
    };
}

export function finishIssue(
    issued: IssueBillingKeyResponse | undefined,
    { onDone, onFail }: Pick<IssueCardProps, 'onDone' | 'onFail'>,
) {
    if (issued?.billingKey && issued.code === undefined)
        onDone(issued.billingKey);
    else onFail(issued?.message ?? '카드 등록을 그만뒀어요.');
}
