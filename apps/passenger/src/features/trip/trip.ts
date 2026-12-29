import type { TripDetail } from './api';

type Row = [string, string];
const TAXI = { MEDIUM: '중형', LARGE: '대형', DELUXE: '모범' };
const MODE = {
    SOLO: '혼자 타기',
    PARTY_ONLY: '일행끼리',
    EXTERNAL_POOL: '같이 타기',
};
const STATUS = {
    ASSIGNED: '배차됨',
    IN_PROGRESS: '운행 중',
    COMPLETED: '운행 완료',
    CANCELED: '취소됨',
    INTERRUPTED: '중간에 끝남',
};
const won = (amount: number) => `${amount.toLocaleString('ko-KR')}원`;
const at = (time: string | null, none: string) =>
    time
        ? new Date(time).toLocaleString('ko-KR', {
              timeZone: 'Asia/Seoul',
              dateStyle: 'medium',
              timeStyle: 'short',
          })
        : none;

export function buildRideRows(trip: TripDetail): Row[] {
    const { driver, vehicle } = trip;
    return [
        ['상태', STATUS[trip.trip_status]],
        ['이용 방식', MODE[trip.mode]],
        ['탄 시각', at(trip.boarded_at, '타지 않음')],
        ['내린 시각', at(trip.alighted_at, '-')],
        [
            '기사',
            driver.rating === null
                ? driver.display_name
                : `${driver.display_name} · 평점 ${driver.rating.toFixed(1)}`,
        ],
        [
            '차량',
            [
                vehicle.plate_number,
                [TAXI[vehicle.taxi_type], vehicle.model, vehicle.color]
                    .filter(Boolean)
                    .join(' · '),
            ].join('\n'),
        ],
    ];
}

/** 정해진 금액만 보여 준다. 혼자 탔으면 우리 일행 요금이 내 요금과 같아 뺀다. */
export function buildFareRows(trip: TripDetail): Row[] {
    const rows: [string, number | null][] = [
        ['혼자 탔을 때 예상', trip.solo_fare_estimate_krw],
        [
            '우리 일행 요금',
            trip.mode === 'SOLO' ? null : trip.party_final_fare_krw,
        ],
        ['내 요금', trip.my_share_amount_krw],
        ['낸 금액', trip.my_paid_amount_krw],
    ];
    return rows.flatMap(([name, amount]): Row[] =>
        amount === null ? [] : [[name, won(amount)]],
    );
}
