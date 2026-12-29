import type { StreamEvent } from '@moata/shared/src/sequence.ts';

/** 함께 타는 상대 일행에게서 받은 가장 최근의 질문과 답. */
export type Arrivals = { ask?: { id: string; sentAt: string }; reply?: { id: string; sentAt: string; expectedAt: string } };
export type Ride = { session: number; callId: string; tripId: string };

const EMPTY: Arrivals = {};

const isId = (id: unknown): id is string => typeof id === 'string' && !!id.trim();

/** 시간대가 있는 ISO 일시이고 실제 있는 날짜인지. */
function isTime(at: unknown): at is string {
  const found = typeof at === 'string' && /^(\d{4}-\d\d-\d\d)T([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)$/.exec(at);
  const day = found && new Date(found[1] + 'T00:00:00Z');
  return !!day && !Number.isNaN(day.getTime()) && day.toISOString().slice(0, 10) === found[1];
}

/**
 * 받은 도착 연락. 서버에 이력 조회가 없어 앱이 실제로 받은 것만 로그인·호출·운행별로 들고 있는다.
 * 화면에 다시 들어와도 남아야 해서 화면 밖에 둔다.
 */
export function createArrivalInbox() {
  const rides = new Map<string, Ride & { seen: Set<string>; shown: Arrivals }>();
  const listeners = new Set<() => void>();
  const keyOf = ({ session, callId, tripId }: Ride) => JSON.stringify([session, callId, tripId]);
  const changed = () => listeners.forEach((listen) => listen());

  function drop(isGone: (ride: Ride) => boolean) {
    let dropped = false;
    for (const [key, ride] of rides) if (isGone(ride)) dropped = rides.delete(key);
    if (dropped) changed();
  }

  return {
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => void listeners.delete(listener);
    },
    get: (ride: Ride) => rides.get(keyOf(ride))?.shown ?? EMPTY,
    /** 도착 연락이면 true. 버리는 것도 true다. 기사 메시지로 다루면 안 된다. */
    receive({ type: event, scope, scope_id, data }: StreamEvent, ride: Ride) {
      if (event !== 'message.received' || data?.kind !== 'ARRIVAL') return false;
      const { call_id, trip_id, arrival_update_id: id, type, sent_at: sentAt, expected_arrival_at: expectedAt } = data;
      if (!isId(ride.callId) || !isId(ride.tripId)) return true;
      if (scope !== 'CALL' || scope_id !== ride.callId || call_id !== ride.callId || trip_id !== ride.tripId) return true;
      if (!isId(id) || !isTime(sentAt)) return true;
      if (type === 'ASK' ? expectedAt != null : type !== 'REPLY' || !isTime(expectedAt)) return true;

      const kept = rides.get(keyOf(ride)) ?? { ...ride, seen: new Set<string>(), shown: EMPTY };
      if (kept.seen.has(id)) return true;
      kept.seen.add(id);
      rides.set(keyOf(ride), kept);
      const slot = type === 'ASK' ? 'ask' : 'reply';
      const last = kept.shown[slot];
      if (last && Date.parse(sentAt) < Date.parse(last.sentAt)) return true;
      kept.shown = { ...kept.shown, [slot]: type === 'ASK' ? { id, sentAt } : { id, sentAt, expectedAt } };
      changed();
      return true;
    },
    /** 이 호출의 승차 전 배정이 끝났다. */
    end: (session: number, callId: string) => drop((ride) => ride.session === session && ride.callId === callId),
    /** 배정이 새 운행으로 확정되면 이전 운행 것은 지운다. */
    keepTrip(session: number, callId: string, tripId: string) {
      // 새 운행을 알아볼 수 없으면 바뀌었다고 볼 근거가 없다.
      if (isId(tripId)) drop((ride) => ride.session === session && ride.callId === callId && ride.tripId !== tripId);
    },
    /** 지금 로그인이 아닌 것은 지운다. */
    keepSession: (session: number) => drop((ride) => ride.session !== session),
  };
}

export const arrivalInbox = createArrivalInbox();
