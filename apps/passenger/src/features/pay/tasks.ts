import type { Attempt, PaymentTask, RequestedTask, TripReceipt } from './api';

export const TASK_NAME: Record<RequestedTask['kind'], string> = {
    CARD_CHANGE: '카드 변경',
    DUPLICATE_CORRECTION: '현장 결제 신고',
};

export const isOpen = ({ status }: Pick<PaymentTask, 'status'>) =>
    status !== 'SUCCEEDED' && status !== 'FAILED';

type Requests = Pick<TripReceipt, 'payable_krw' | 'payments' | 'tasks'>;

/** 돌려받은 돈이 없고 처리 중인 요청도 없는 결제만 카드를 바꾼다. 마지막 판단은 서버가 한다. */
export const canChangeCard = (
    { payable_krw, payments, tasks }: Requests,
    paid: Attempt,
) =>
    payable_krw > 0 &&
    paid.refundable_krw === payable_krw &&
    !tasks.some(isOpen) &&
    // 한 번 바꾸려다 되돌린 결제는 서버가 다시 받지 않는다
    !payments.some(
        (p) =>
            p.previous_payment_id === paid.payment_id && p.status !== 'FAILED',
    );

export const canReport = ({ tasks }: Pick<Requests, 'tasks'>, paid: Attempt) =>
    paid.refundable_krw > 0 &&
    !tasks.some(
        (task) =>
            isOpen(task) ||
            (task.kind === 'DUPLICATE_CORRECTION' &&
                task.status === 'SUCCEEDED'),
    );

/** 종류마다 마지막 요청 하나. 여러 번 실패해도 목록이 길어지지 않는다. */
export const listLatest = (tasks: RequestedTask[]) =>
    tasks.filter(
        (task, i) => !tasks.slice(i + 1).some((next) => next.kind === task.kind),
    );

const STATE = { SUCCEEDED: '완료', FAILED: '처리 안 됨' };
export const describeState = (task: Pick<PaymentTask, 'status'>) =>
    task.status === 'SUCCEEDED' || task.status === 'FAILED'
        ? STATE[task.status]
        : '처리 중';

export function describeTask(
    task: Pick<PaymentTask, 'kind' | 'status' | 'fail_reason'>,
): { title: string; body: string } {
    const reason = task.fail_reason
        ? `${task.fail_reason.replace(/\.$/, '')}. `
        : '';
    const at = isOpen(task) ? 0 : task.status === 'SUCCEEDED' ? 1 : 2;
    if (task.kind === 'CARD_CHANGE')
        return [
            {
                title: '카드를 바꾸고 있어요',
                body: '새 카드로 승인받은 뒤 이전 결제를 취소해요. 이 화면을 나가도 계속 처리해요.',
            },
            {
                title: '카드를 바꿨어요',
                body: '이전 카드의 결제는 취소했어요. 카드사 내역에는 조금 늦게 보일 수 있어요.',
            },
            {
                title: '카드를 바꾸지 못했어요',
                body: `${reason}처음 결제가 그대로 남아 있으니 다시 결제하지 않아도 돼요.`,
            },
        ][at];
    if (task.kind === 'DUPLICATE_CORRECTION')
        return [
            {
                title: '현장 결제를 확인하고 있어요',
                body: '두 번 낸 것이 맞으면 앱 결제를 취소해 드려요. 확인하는 동안에는 카드를 바꿀 수 없어요.',
            },
            {
                title: '앱 결제를 취소했어요',
                body: '돌려받은 금액은 이용 영수증에서 볼 수 있어요.',
            },
            {
                title: '앱 결제를 취소하지 않았어요',
                body: `${reason}앱 결제는 그대로예요.`,
            },
        ][at];
    return [
        { title: '결제를 처리하고 있어요', body: '끝나면 여기에 보여요.' },
        { title: '처리가 끝났어요', body: '자세한 내용은 이용 영수증에서 볼 수 있어요.' },
        { title: '처리하지 못했어요', body: reason.trim() },
    ][at];
}

/** 서버 시각을 신고 화면의 날짜와 시각 칸에 넣을 한국 시간으로. */
export function toKoreanFields(at: string): { date: string; time: string } {
    const korea = new Date(new Date(at).getTime() + 9 * 3600_000).toISOString();
    return { date: korea.slice(0, 10), time: korea.slice(11, 16) };
}

/** 적은 날짜와 시각(한국 시간)을 서버에 보낼 값으로. 없는 날짜나 시각이면 null. */
export function readPaidAt(date: string, time: string): string | null {
    const day = date.replace(/\D/g, '');
    const clock = /^(\d{1,2}):?(\d{2})$/.exec(time.trim());
    if (day.length !== 8 || !clock) return null;
    const iso = `${day.slice(0, 4)}-${day.slice(4, 6)}-${day.slice(6)}`;
    const midnight = new Date(`${iso}T00:00:00Z`);
    if (
        Number.isNaN(midnight.getTime()) ||
        !midnight.toISOString().startsWith(iso) || // 2월 30일
        Number(clock[1]) > 23 ||
        Number(clock[2]) > 59
    )
        return null;
    return `${iso}T${clock[1].padStart(2, '0')}:${clock[2]}:00+09:00`;
}

/** 적은 금액. 숫자가 아니거나 0원이거나 서버 한도(1,000만 원)를 넘으면 null. */
export function readAmount(text: string): number | null {
    const value = text.trim().replaceAll(',', '');
    const amount = /^\d+$/.test(value) ? Number(value) : 0;
    return amount > 0 && amount <= 10_000_000 ? amount : null;
}
