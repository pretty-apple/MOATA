import { api } from '../auth/api';

type Ridden = {
  trip_id: string; trip_no: string; origin_name: string | null; destination_name: string | null
  passenger_count: number; started_at: string | null; ended_at: string | null; total_fare_krw: number
};
export type HistoryTrip = Ridden & { status: 'COMPLETED' | 'INTERRUPTED' };
export type HistoryPage = { date: string; trip_count: number; total_fare_krw: number; items: HistoryTrip[]; page: number; size: number; total_count: number };
export type TripFares = Ridden & {
  trip_status: string; is_settled: boolean
  parties: { call_id: string; fare_krw: number; headcount: number; payment_type: 'CARD' | 'ON_SITE' }[]
};

export const listTrips = (day: string, page: number) => api.request<HistoryPage>('GET', `/driver/trips?date=${day}&page=${page}`);
export const getFares = (tripId: string) => api.request<TripFares>('GET', `/driver/trips/${encodeURIComponent(tripId)}/fares`);

export const won = (amount: number) => `${amount.toLocaleString('ko-KR')}원`;
export const clock = (at: string | null) => (at ? new Date(at).toLocaleTimeString('ko-KR', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }) : '-');
export const routeOf = (trip: Ridden) => [trip.origin_name, trip.destination_name].filter(Boolean).join(' → ') || '경로 기록 없음';
