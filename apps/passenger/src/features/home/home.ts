import type { Wallet } from '../benefits/api';
import type { Trip } from '../pay/api';

const DAY = 86_400_000;
const KOREA = 9 * 3_600_000;

export function districtOf(address: string | null | undefined): string | null {
  const [province, city, district] = (address ?? '').trim().split(/\s+/);
  if (!province) return null;
  if (!city || !/[시군구]$/.test(city)) return province;
  return city.endsWith('시') && district?.endsWith('구') ? `${city} ${district}` : `${province.replace(/(특별|광역)시$/, '')} ${city}`;
}

const dayOf = (at: number) => Math.floor((at + KOREA) / DAY);

export function agoText(at: string, now: number): string {
  const days = dayOf(now) - dayOf(Date.parse(at));
  if (days <= 0) return '오늘';
  if (days === 1) return '어제';
  return days < 7 ? `${days}일 전` : new Date(at).toLocaleDateString('ko-KR', { timeZone: 'Asia/Seoul' });
}

export function inTime<T>(work: Promise<T>, ms: number): Promise<T> {
  let timer: ReturnType<typeof setTimeout>;
  const late = new Promise<never>((_, reject) => (timer = setTimeout(() => reject(new Error('late')), ms)));
  return Promise.race([work, late]).finally(() => clearTimeout(timer));
}

type Ridden = Trip & { trip_id: string; started_at: string };

export const latestTrip = (items: Trip[]): Ridden | null =>
  items
    .filter((one): one is Ridden => !!one.trip_id && !!one.started_at && one.call_status === 'COMPLETED')
    .sort((a, b) => Date.parse(b.started_at) - Date.parse(a.started_at))[0] ?? null;

export const usableCoupons = (wallet: Pick<Wallet, 'coupons'>) => wallet.coupons.filter((one) => one.status === 'AVAILABLE').length;

export function couponText(wallet: Wallet | null): { note: string; title: string } {
  if (!wallet) return { note: '내 혜택을 확인해 보세요', title: '쿠폰·포인트 보기' };
  if (!wallet.coupons.length) return { note: '다른 일행과 처음 같이 탈 때 2,000원 할인', title: '첫 같이 타기 쿠폰 받기' };
  const count = usableCoupons(wallet);
  return { note: count ? `쓸 수 있는 쿠폰이 ${count}장 있어요` : `내 포인트 ${wallet.point_balance.toLocaleString('ko-KR')}P`, title: '쿠폰·포인트 보기' };
}
