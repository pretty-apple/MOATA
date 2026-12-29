import type {
    CaseCreateRequest,
    CaseStatus,
    LostItemCreateRequest,
} from './api';

export const INQUIRIES: [string, string][] = [
    ['CALL', '호출·배차'],
    ['POOL', '같이 타기'],
    ['FARE', '요금·결제'],
    ['ACCOUNT', '계정'],
];
/** 어느 운행인지 있어야 접수한다. */
export const REPORTS: [string, string][] = [
    ['VEHICLE_MISMATCH', '안내와 다른 차가 왔어요'],
    ['PASSENGER_DISCOMFORT', '함께 탄 승객이 불편했어요'],
    ['EXTRA_CHARGE', '기사가 돈을 더 요구했어요'],
    ['EARLY_DROPOFF', '목적지 전에 내려 줬어요'],
];
// 다른 화면이나 운영자가 접수한 것
const OTHERS: [string, string][] = [
    ['LOST_ITEM', '분실물'],
    ['NO_SHOW', '미탑승 신고'],
];

export const nameCategory = (category: string) =>
    [...INQUIRIES, ...REPORTS, ...OTHERS].find(
        ([code]) => code === category,
    )?.[1] ?? '문의';

export const STATUS: Record<CaseStatus, string> = {
    RECEIVED: '접수',
    IN_PROGRESS: '처리 중',
    RESOLVED: '처리 완료',
};

export type CaseDraft = {
    category: string;
    body: string;
    plate: string;
    tripId: string | undefined;
};

export function buildCase({
    category,
    body,
    plate,
    tripId,
}: CaseDraft): CaseCreateRequest | null {
    const isReport = REPORTS.some(([code]) => code === category);
    if (!category || !body.trim() || (isReport && !tripId)) return null;
    return {
        category,
        body: body.trim(),
        ...(tripId ? { trip_id: tripId } : null),
        // 차량 번호는 차가 다를 때만 받는다. 종류를 바꾸기 전에 적은 번호를 보내지 않는다
        ...(category === 'VEHICLE_MISMATCH' && plate.trim()
            ? { reported_plate_number: plate.trim() }
            : null),
    };
}

export type LostItemDraft = {
    name: string;
    features: string;
    location: string;
    lostAt: string | null;
};

/** 물건 이름만 있으면 접수한다. */
export function buildLostItem({
    name,
    features,
    location,
    lostAt,
}: LostItemDraft): LostItemCreateRequest | null {
    if (!name.trim()) return null;
    return {
        item_name: name.trim(),
        features: features.trim() || null,
        lost_location: location.trim() || null,
        lost_at: lostAt,
    };
}
