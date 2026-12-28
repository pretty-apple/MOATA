import type { Choice, Coupon, HistoryEntry } from './api';

const ACTION: Record<HistoryEntry['action'], string> = {
    ISSUE: '받음',
    RESERVE: '사용 예약',
    RELEASE: '예약 취소',
    USE: '사용 완료',
    RESTORE: '환불로 돌려받음',
    EXPIRE: '기한 지남',
};
export const COUPON_STATE: Record<Coupon['status'], string> = {
    AVAILABLE: '사용 가능',
    RESERVED: '사용 예약됨',
    USED: '사용 완료',
    EXPIRED: '기한 지남',
};
const CONDITION: Record<string, string> = {
    POOL_ONLY: '다른 일행과 같이 탈 때',
};

const count = (amount: number) => amount.toLocaleString('ko-KR');
export const point = (amount: number) => `${count(amount)}P`;
export const describeCondition = (condition: string) =>
    CONDITION[condition] ?? '';
export const koreanDate = (at: string) =>
    new Date(at).toLocaleDateString('ko-KR', { timeZone: 'Asia/Seoul' });

/** 사용 완료는 예약할 때 이미 뺀 금액이다. 부호를 붙이면 두 번 빠진 것처럼 보인다. */
export function describeEntry(
    entry: Pick<HistoryEntry, 'kind' | 'action' | 'amount'>,
): { title: string; amount: string } {
    const sign =
        entry.action === 'USE' || !entry.amount
            ? ''
            : entry.amount < 0
              ? '-'
              : '+';
    const unit = entry.kind === 'POINT' ? 'P' : '원';
    return {
        title: `${entry.kind === 'POINT' ? '포인트' : '쿠폰'} ${ACTION[entry.action] ?? '변경'}`,
        amount: `${sign}${count(Math.abs(entry.amount))}${unit}`,
    };
}

/** 이 호출에 고를 수 있는 쿠폰. 이미 이 호출에 잡아 둔 것도 다시 고를 수 있다. */
export const listChoices = (coupons: Coupon[], reserved: string | null) =>
    coupons.filter(
        (c) => c.status === 'AVAILABLE' || c.coupon_id === reserved,
    );

/** 입력한 글자를 포인트로. 비우면 0, 한도를 넘거나 숫자가 아니면 null. */
export function readPoint(text: string, limit: number): number | null {
    const value = text.trim().replaceAll(',', '');
    if (!/^\d*$/.test(value)) return null;
    const amount = Number(value);
    return amount <= limit ? amount : null;
}

export const isSame = (a: Choice, b: Choice) =>
    a.coupon_id === b.coupon_id && a.point_amount === b.point_amount;
