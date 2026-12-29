import { ApiError, type Api } from '@moata/shared/src/api.ts';
import { createKeys } from '@moata/shared/src/synced.ts';

const LOCATE_MS = 3000;

type Request = Api['request'];
export type Here = { lat: number; lng: number };
export type Report = { caseNo: string | null; isHeld: boolean };

export async function recordOpening({ request, callId, locate }: { request: Request; callId: string; locate: () => Promise<Here | null> }): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const late = new Promise<null>((resolve) => (timer = setTimeout(() => resolve(null), LOCATE_MS)));
  const here = await Promise.race([locate().catch(() => null), late]);
  clearTimeout(timer);
  await request('POST', `/customer/calls/${encodeURIComponent(callId)}/safety-events`, { body: here ?? {} });
}

export function createReport({ request, callId, newKey }: { request: Request; callId: string; newKey: () => string }) {
  const path = `/customer/calls/${encodeURIComponent(callId)}/non-boarding-reports`;
  const keyOf = createKeys(newKey);
  return async (text: string): Promise<Report> => {
    const body = { description: text.trim() || null };
    try {
      const { case_no, is_billing_held } = await request<{ case_no: string; is_billing_held: boolean }>('POST', path, { body, idempotencyKey: keyOf(path, body) });
      return { caseNo: case_no, isHeld: is_billing_held };
    } catch (e) {
      if (e instanceof ApiError && e.code === 'REPORT_ALREADY_EXISTS') return { caseNo: null, isHeld: false };
      throw e;
    }
  };
}

export function reportText({ caseNo, isHeld }: Report): { title: string; note: string } {
  if (!caseNo) return { title: '이미 접수된 신고예요', note: '접수한 내용을 확인하고 있어요.' };
  return { title: `신고를 접수했어요 · ${caseNo}`, note: isHeld ? '확인하는 동안 내 요금 청구를 멈췄어요.' : '접수한 내용을 확인할게요.' };
}
