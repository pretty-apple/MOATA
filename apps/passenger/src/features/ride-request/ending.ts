import type { Dispatch } from '../pool/api';

const FAILED: Record<string, string> = {
  WAIT_EXPIRED: '기다리는 시간 안에 택시를 찾지 못했어요. 요금은 받지 않아요.',
  VEHICLE_BREAKDOWN: '배정된 차량이 고장 나 운행할 수 없게 됐어요. 요금은 받지 않아요.',
  DRIVER_CANCELED: '기사님이 취소했고, 남은 시간 안에 다른 택시를 찾지 못했어요. 요금은 받지 않아요.',
};

type Ending = { title: string; note: string; canCallAgain: boolean };

const ENDINGS: Record<string, Ending> = {
  CANCELED: { title: '취소한 호출이에요', note: '이 호출은 더 진행되지 않아요.', canCallAgain: true },
  COMPLETED: { title: '이용이 끝난 호출이에요', note: '요금과 영수증은 이용 내역에서 볼 수 있어요.', canCallAgain: false },
  NO_SHOW: { title: '탑승하지 않은 호출이에요', note: '이 호출은 더 진행되지 않아요.', canCallAgain: false },
};

export const endingOf = (status: string, reason: string | null): Ending =>
  status === 'UNMATCHED'
    ? { title: '택시를 찾지 못했어요', note: FAILED[reason ?? ''] ?? '요금은 받지 않아요.', canCallAgain: true }
    : (ENDINGS[status] ?? { title: '끝난 호출이에요', note: '이 호출은 더 진행되지 않아요.', canCallAgain: false });

export const isClosing = ({ dispatch_status, call_status }: Pick<Dispatch, 'dispatch_status' | 'call_status'>) =>
  dispatch_status === 'ENDED' && call_status === 'REQUESTED';
