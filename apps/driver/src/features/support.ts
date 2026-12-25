export const CATEGORIES = [['ACCOUNT', '계정'], ['APPLICATION', '가입·차량 심사'], ['CALL', '호출'], ['FARE', '요금']] as const;
export type Case = { case_id: string; case_no: string; category: string; status: 'RECEIVED' | 'IN_PROGRESS' | 'RESOLVED'; created_at: string };
export type CaseDetail = Case & { body: string; replies: { reply_id: string; body: string; sent_at: string }[] };

export const STATUS = { RECEIVED: '접수', IN_PROGRESS: '처리 중', RESOLVED: '답변 완료' };
export const categoryName = (code: string) => (code === 'FOUND_ITEM' ? '습득물 신고' : (CATEGORIES.find(([one]) => one === code)?.[1] ?? '문의'));
export const timeOf = (at: string) => new Date(at).toLocaleString('ko-KR', { dateStyle: 'short', timeStyle: 'short' });
