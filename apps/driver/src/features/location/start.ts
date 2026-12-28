import { ApiError } from '../../../../packages/shared/src/api.ts';
import { toPosition } from '../navigation/guide.ts';

export type Place = { lat: number; lng: number; accuracy_meters: number };
type Phone = {
  /** 위치를 쓸 수 없는 이유. 쓸 수 있으면 빈 문자열이다. */
  problem: () => Promise<string>;
  locate: () => Promise<Parameters<typeof toPosition>[0]>;
  now: () => number;
  waitMs: number;
};

const TOO_OLD_MS = 10_000;
const NOT_FOUND = '지금 위치를 찾지 못했어요. 하늘이 트인 곳에서 다시 눌러 주세요.';
const refuse = (reason: string) => new ApiError(0, 'NO_LOCATION', reason);

/** 영업을 시작할 때 서버에 보낼 지금 위치. 하나라도 모르면 보낼 수 없으므로 이유를 알린다. */
export async function startPlace({ problem, locate, now, waitMs }: Phone): Promise<Place> {
  const reason = await problem().catch(() => NOT_FOUND);
  if (reason) throw refuse(reason);
  let timer: ReturnType<typeof setTimeout> | undefined;
  const late = new Promise<null>((resolve) => (timer = setTimeout(() => resolve(null), waitMs)));
  const found = await Promise.race([locate().catch(() => null), late]).finally(() => clearTimeout(timer));
  const position = found && toPosition(found);
  if (!position || now() - position.time > TOO_OLD_MS) throw refuse(NOT_FOUND);
  const { lat, lng, accuracy } = position;
  if (!(Math.abs(lat) <= 90 && Math.abs(lng) <= 180 && Number.isFinite(accuracy))) throw refuse(NOT_FOUND);
  return { lat, lng, accuracy_meters: accuracy };
}
