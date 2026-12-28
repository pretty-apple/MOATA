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
    is_locked: boolean;
};
export type Trip = {
    call_id: string;
    started_at: string;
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

type CardCreateRequest = { billing_auth_key: string };
type PaymentCreateRequest = { method_id: string; confirmed_amount_krw: number };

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
