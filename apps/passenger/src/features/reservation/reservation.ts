import type { Place, RideRoute } from '../ride-request/handoff';
import type {
    Reservation,
    ReservationChanges,
    ReservationStatus,
    TaxiType,
} from './api';

export const TAXI: [TaxiType, string][] = [
    ['MEDIUM', '일반'],
    ['DELUXE', '모범'],
];
export const STATUS: Record<ReservationStatus, string> = {
    REQUESTED: '기사 찾는 중',
    PROVISIONAL: '기사 확인 중',
    CONFIRMED: '기사 배정됨',
    BOARDED: '이용 중',
    COMPLETED: '이용 완료',
    CANCELED: '취소됨',
    UNMATCHED: '기사를 찾지 못함',
    NO_SHOW: '미탑승',
};
export const UPCOMING: ReservationStatus[] = [
    'REQUESTED',
    'PROVISIONAL',
    'CONFIRMED',
    'BOARDED',
];
/** 서버는 이름의 모양만 본다. */
export const REASONS: [string, string][] = [
    ['CHANGE_OF_PLAN', '일정이 바뀌었어요'],
    ['WRONG_INFO', '시간이나 장소를 잘못 골랐어요'],
    ['OTHER_TRANSPORT', '다른 방법으로 갈 거예요'],
    ['OTHER', '다른 이유예요'],
];

const MINUTE = 60_000;
const EARLIEST = 10 * MINUTE;
const inKorea = (at: number) => new Date(at + 9 * 60 * MINUTE).toISOString();
/** 한국 시간 18:30 */
export const clockOf = (at: string | number) =>
    inKorea(new Date(at).getTime()).slice(11, 16);
/** 한국 시간으로 날짜와 시각 */
export const nameTime = (at: string) =>
    new Date(at).toLocaleString('ko-KR', {
        timeZone: 'Asia/Seoul',
        dateStyle: 'medium',
        timeStyle: 'short',
    });

export type Time = { scheduledAt: string | null; hint: string };

/** 오늘 탈 시각. 서버는 한국 시간으로 오늘이고 10분 넘게 남은 시각만 받는다. */
export function readTime(text: string, now: number): Time {
    const today = inKorea(now).slice(0, 10);
    // 초를 올린다. 버리면 안내한 시각을 서버가 거절한다
    const first = Math.ceil((now + EARLIEST) / MINUTE) * MINUTE;
    const refuse = (hint: string) => ({ scheduledAt: null, hint });
    if (inKorea(first).slice(0, 10) !== today)
        return refuse('오늘은 더 예약할 수 없어요. 자정이 지난 뒤 예약해 주세요.');
    if (!text.trim()) return refuse('');
    const clock = /^(\d{1,2}):?(\d{2})$/.exec(text.trim());
    if (!clock || Number(clock[1]) > 23 || Number(clock[2]) > 59)
        return refuse('18:30처럼 적어 주세요.');
    const scheduledAt = `${today}T${clock[1].padStart(2, '0')}:${clock[2]}:00+09:00`;
    if (Date.parse(scheduledAt) < first)
        return refuse(`오늘 ${clockOf(first)}부터 예약할 수 있어요.`);
    return { scheduledAt, hint: '' };
}

/** 처음 보여 줄 시각. 한 시간 뒤를 10분 단위로 올린다. 오늘을 넘으면 비워 둔다. */
export function suggestTime(now: number): string {
    const step = 10 * MINUTE;
    const later = Math.ceil((now + 60 * MINUTE) / step) * step;
    const isToday = inKorea(later).slice(0, 10) === inKorea(now).slice(0, 10);
    return isToday ? clockOf(later) : '';
}

export const isSamePoint = (a: Place, b: Place) =>
    a.lat === b.lat && a.lng === b.lng;

/** 서버는 주소가 빈 장소를 받지 않는다. */
export const fillAddress = (place: Place): Place => ({
    ...place,
    address: place.address || place.name,
});

/** 바뀐 것만 담는다. 바뀐 것이 없으면 null. */
export function buildChanges(
    old: Reservation,
    { origin, destination }: RideRoute,
    scheduledAt: string,
): ReservationChanges | null {
    const isMoved = (a: Place, b: Place) =>
        !isSamePoint(a, b) ||
        a.name !== b.name ||
        fillAddress(a).address !== fillAddress(b).address;
    const changes = {
        ...(isMoved(old.origin, origin) && { origin: fillAddress(origin) }),
        ...(isMoved(old.destination, destination) && {
            destination: fillAddress(destination),
        }),
        ...(Date.parse(old.scheduled_at) !== Date.parse(scheduledAt) && {
            scheduled_at: scheduledAt,
        }),
    };
    return Object.keys(changes).length ? changes : null;
}

export const canChange = ({ status }: Pick<Reservation, 'status'>) =>
    status === 'REQUESTED';
export const canCancel = ({ status }: Pick<Reservation, 'status'>) =>
    status === 'REQUESTED' || status === 'PROVISIONAL' || status === 'CONFIRMED';

export const describeFailure = (reason: string | null) =>
    reason === 'VEHICLE_BREAKDOWN'
        ? '배정된 차량이 고장 나 운행할 수 없게 됐어요. 요금은 받지 않아요.'
        : '예약한 시각까지 갈 수 있는 기사를 찾지 못했어요. 요금은 받지 않아요.';
