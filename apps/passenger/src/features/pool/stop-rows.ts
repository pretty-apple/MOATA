import { koreanTime } from '../ride-request/format.ts';
import type { Proposal } from './api';

export const stopRows = (
  { pickup_at, entrance, stops }: Pick<Proposal, 'pickup_at' | 'entrance' | 'stops'>,
  stations?: { mine: string; other: string },
) => [
  { key: 'pickup', time: koreanTime(pickup_at), title: entrance ?? '타는 곳 확인 중', isMine: false },
  ...[...stops].sort((a, b) => a.sequence - b.sequence).map(({ sequence, arrival_seconds, is_mine }) => ({
    key: `${sequence}`, time: koreanTime(new Date(Date.parse(pickup_at) + arrival_seconds * 1000).toISOString()),
    title: stations && stops.length === 2
      ? (is_mine ? stations.mine + ' · 우리 일행' : stations.other + ' · 상대 일행')
      : (is_mine ? '우리 일행 하차' : '다른 일행 하차'),
    isMine: is_mine,
  })),
];
