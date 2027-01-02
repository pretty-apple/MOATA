import type {
    Attempt,
    Breakdown,
    PartyBreakdown,
    PartyShare,
    TripReceipt,
} from './api';

export type Row = [string, string];
export const won = (amount: number) => `${amount.toLocaleString('ko-KR')}원`;
const minus = (amount: number) => `-${won(amount)}`;

export const PARTY_STATE: Record<PartyShare['payment_state'], string> = {
    PAID: '납부 완료',
    CHECKING: '결제 확인 중',
    RETRY_REQUIRED: '다시 결제해야 해요',
    UNPAID: '결제 전',
};

/** 결제할 금액을 어떻게 나눴는지. 외부 동승은 먼저 내려도 제안에서 본 비율 그대로다. */
export const splitRule = (mode: Breakdown['mode']) =>
    mode === 'EXTERNAL_POOL'
        ? '제안에서 본 비율대로 나눠서 각자 결제해요.'
        : '직접 탄 구간만 나눠서 각자 결제해요.';

/** 구간 몫에서 낼 금액까지. 줄을 모두 더하면 낼 금액과 같다. */
export function buildShareRows(b: Breakdown): Row[] {
    // 정산한 뒤 운영자가 금액을 고쳤으면 그 차이도 보여 준다. 숨기면 합이 맞지 않는다
    const adjusted =
        b.payable_amount_krw -
        (b.subtotal_krw +
            b.booking_fee_krw -
            b.cap_adjustment_krw -
            b.coupon_discount_krw -
            b.point_discount_krw);
    const rows: Row[] = [
        [
            b.mode === 'EXTERNAL_POOL'
                ? '제안 비율로 나눈 내 몫'
                : '탄 구간의 내 몫',
            won(b.subtotal_krw),
        ],
    ];
    if (b.booking_fee_krw)
        rows.push([
            b.mode === 'EXTERNAL_POOL' ? '동승 호출료' : '예약료',
            won(b.booking_fee_krw),
        ]);
    if (b.cap_adjustment_krw)
        rows.push([
            '상한을 넘어 모아타가 낸 금액',
            minus(b.cap_adjustment_krw),
        ]);
    if (b.coupon_discount_krw)
        rows.push(['쿠폰', minus(b.coupon_discount_krw)]);
    if (b.point_discount_krw)
        rows.push(['포인트', minus(b.point_discount_krw)]);
    if (adjusted)
        rows.push([
            '금액 정정',
            adjusted < 0 ? minus(-adjusted) : won(adjusted),
        ]);
    return rows;
}

export function buildSegmentRows(segments: TripReceipt['segments']): Row[] {
    return segments.map((s) => [
        `${s.sequence}구간 ${s.from_name} → ${s.to_name}`,
        s.my_krw === null
            ? '타지 않음'
            : `${won(s.fare_krw)} · ${s.rider_count}명 → ${won(s.my_krw)}`,
    ]);
}

/** 우리 일행의 구간 합계에서 낼 금액까지. */
export function buildPartyRows(b: PartyBreakdown): Row[] {
    const rows: Row[] = [['우리 일행의 구간 합계', won(b.subtotal_krw)]];
    if (b.booking_fee_krw)
        rows.push(['동승 호출료·예약료', won(b.booking_fee_krw)]);
    if (b.cap_adjustment_krw)
        rows.push([
            '상한을 넘어 모아타가 낸 금액',
            minus(b.cap_adjustment_krw),
        ]);
    rows.push(['우리 일행이 낼 금액', won(b.final_fare_krw)]);
    return rows;
}

export const buildPartySegmentRows = (
    segments: PartyBreakdown['segments'],
): Row[] =>
    segments.map((s) => [
        `${s.sequence}구간`,
        `${won(s.meter_fare_krw)} · ${s.rider_count}명 → 우리 일행 ${won(s.party_amount_krw)}`,
    ]);

/** 결제할 수 있는지. CHECKING일 때 다시 결제하면 두 번 낼 수 있다. */
export function getPayState(
    receipt: Pick<TripReceipt, 'status' | 'is_billing_held' | 'payments'>,
): 'PAID' | 'VOIDED' | 'HELD' | 'CHECKING' | 'RETRY' | 'UNPAID' {
    if (receipt.status !== 'UNPAID') return receipt.status;
    if (receipt.is_billing_held) return 'HELD';
    const last = receipt.payments.at(-1)?.status;
    if (last === 'PENDING' || last === 'CHECKING') return 'CHECKING';
    return last === 'FAILED' ? 'RETRY' : 'UNPAID';
}

/**
 * 지금 유효한 승인. 카드를 바꾸면 새 카드의 승인이 뒤에 온다.
 * 옛 결제를 취소하지 못해 새 승인을 되돌렸으면 돈이 남아 있는 옛 결제다.
 */
export function findApproved(payments: Attempt[]): Attempt | undefined {
    const approved = payments.filter((p) => p.status === 'APPROVED');
    return approved.filter((p) => p.refundable_krw > 0).at(-1) ?? approved.at(-1);
}
