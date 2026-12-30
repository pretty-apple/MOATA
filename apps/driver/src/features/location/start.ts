import { ApiError } from '../../../../packages/shared/src/api.ts';
import { toPosition } from '../navigation/guide.ts';

export type Place = { lat: number; lng: number; accuracy_meters: number };
/** 잰 위치와, 지금 보내도 될 만큼 새것인지. */
export type Measured = { place: Place; isFresh: () => boolean };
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
export async function startPlace({ problem, locate, now, waitMs }: Phone): Promise<Measured> {
  const reason = await problem().catch(() => NOT_FOUND);
  if (reason) throw refuse(reason);
  let timer: ReturnType<typeof setTimeout> | undefined;
  const late = new Promise<null>((resolve) => (timer = setTimeout(() => resolve(null), waitMs)));
  const found = await Promise.race([locate().catch(() => null), late]).finally(() => clearTimeout(timer));
  const position = found && toPosition(found);
  if (!position) throw refuse(NOT_FOUND);
  const { lat, lng, accuracy, time } = position;
  const foundAt = now();
  const age = Math.max(0, foundAt - time); // GPS 시각이 휴대폰 시계보다 앞설 수 있다
  const isValid = [lat, lng, accuracy, time].every(Number.isFinite) && Math.abs(lat) <= 90 && Math.abs(lng) <= 180;
  if (!isValid || age > TOO_OLD_MS) throw refuse(NOT_FOUND);
  const isFresh = () => now() >= foundAt && age + now() - foundAt <= TOO_OLD_MS;
  return { place: { lat, lng, accuracy_meters: accuracy }, isFresh };
}
