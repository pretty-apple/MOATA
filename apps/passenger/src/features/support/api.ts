import { api } from '../auth/api';

export type CaseStatus = 'RECEIVED' | 'IN_PROGRESS' | 'RESOLVED';
export type Case = {
    case_id: string;
    case_no: string;
    category: string;
    status: CaseStatus;
    created_at: string;
};
export type CaseDetail = Case & {
    body: string;
    trip_id: string | null;
    replies: { reply_id: string; body: string; sent_at: string | null }[];
    result_summary: string | null; // 처리가 끝난 문의에만 있다
};
export type CasePage = {
    items: Case[];
    page: number;
    size: number;
    total_count: number;
};
export type CaseCreateRequest = {
    category: string;
    body: string;
    trip_id?: string;
    reported_plate_number?: string;
};
export type LostItemCreateRequest = {
    item_name: string;
    features: string | null;
    lost_location: string | null;
    lost_at: string | null;
};

export function listCases(page: number): Promise<CasePage> {
    return api.request<CasePage>('GET', `/customer/cases?page=${page}`);
}

export function getCase(caseId: string): Promise<CaseDetail> {
    return api.request<CaseDetail>(
        'GET',
        `/customer/cases/${encodeURIComponent(caseId)}`,
    );
}

export function createCase(
    body: CaseCreateRequest,
    idempotencyKey: string,
): Promise<Case> {
    return api.request<Case>('POST', '/customer/cases', {
        body,
        idempotencyKey,
    });
}

/** 분실물도 문의로 접수된다. 진행 상태와 답변은 문의에서 본다. */
export function createLostItem(
    tripId: string,
    body: LostItemCreateRequest,
    idempotencyKey: string,
): Promise<Pick<Case, 'case_id' | 'case_no'>> {
    return api.request(
        'POST',
        `/customer/trips/${encodeURIComponent(tripId)}/lost-items`,
        { body, idempotencyKey },
    );
}
