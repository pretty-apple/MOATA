import type { Position } from '../navigation/guide.ts';
import type { DutyStatus } from '../shift/duty.ts';

const EVERY_MS: Partial<Record<DutyStatus, number>> = { ONLINE: 5000, ASSIGNED: 2500, ON_TRIP: 2500 };
const TOO_OLD_MS = 10_000;
const SILENT_MS = 15_000;
const RESERVED = 100;
const KEPT_SHIFTS = 10;

type Links = {
  send: (message: object) => boolean;
  /** 서버의 실제 시각보다 앞서지 않는 시각이어야 한다. 앞선 위치를 저장하면 서버가 그 기사를 배정에서 뺀다. */
  now: () => number | null;
  phoneNow: () => number;
  current: () => { shiftId: string | undefined; duty: DutyStatus };
  saved: Saved;
};

/** 저장소를 읽지 못하면 `read`는 null이다. 저장된 것이 없는 0과 다르다. */
type Saved = { read: (shiftId: string) => number | null; write: (shiftId: string, seq: number) => boolean };

/** 근무별로 쓴 순번. 앱을 다시 열거나 다른 계정을 다녀와도 같은 근무에서는 이어서 올린다. 최근 근무만 남기고 위치는 저장하지 않는다. */
export function createSaved({ get, set }: { get: () => string | null; set: (value: string) => void }): Saved {
  const all = (): [string, number][] => {
    const text = get(); // 읽지 못한 것을 빈 값으로 여기면 다른 근무의 순번을 덮어쓴다
    try {
      const saved = JSON.parse(text ?? '[]');
      return Array.isArray(saved) ? saved.filter((one) => Array.isArray(one) && typeof one[0] === 'string' && Number.isInteger(one[1])) : [];
    } catch {
      return [];
    }
  };
  return {
    read(shiftId) {
      try {
        return all().find(([id]) => id === shiftId)?.[1] ?? 0;
      } catch {
        return null;
      }
    },
    write(shiftId, seq) {
      try {
        set(JSON.stringify([[shiftId, seq], ...all().filter(([id]) => id !== shiftId)].slice(0, KEPT_SHIFTS)));
        return true;
      } catch {
        return false;
      }
    },
  };
}

/** 위치 전송. 잴 때마다 지금 근무를 확인해 간격과 순번을 맞춘다. 가장 새로운 측정만 보내고, 못 보낸 위치는 남기지 않는다. */
export function createReporter({ send, now, phoneNow, current, saved }: Links) {
  let shift: string | undefined;
  let beganAt = 0;
  let seq = 0;
  let reserved = 0; // 여기까지는 다시 저장하지 않고 쓴다
  let isLoaded = false;
  let stuckAt: number | null = null; // 저장소를 쓰지 못하기 시작한 때
  let sentAt = -Infinity;
  let heardAt = 0;
  let measuredAt = -Infinity;
  let fixedAt = -Infinity; // 휴대폰 시계로 잰 마지막 측정. 서버 시각이 다듬어져도 같은 측정을 새것으로 보지 않는다
  /** 휴대폰 시계로 `at`보다 먼저 잰 측정인지. 시계를 크게 되돌렸으면 견주지 않는다. */
  const isBefore = (time: number, at: number) => time < at && at - time < TOO_OLD_MS;
  /** 다음 순번을 저장해 뒀는지. 저장소를 계속 쓸 수 없으면 위치가 끊기지 않게 잠시 뒤부터 그냥 보낸다. */
  function reserve(shiftId: string) {
    const last = isLoaded ? null : saved.read(shiftId);
    if (last !== null) {
      isLoaded = true;
      seq = Math.max(seq, last);
      reserved = last;
    }
    if (isLoaded && seq >= reserved && saved.write(shiftId, seq + RESERVED)) reserved = seq + RESERVED;
    if (seq < reserved) {
      stuckAt = null;
      return true;
    }
    stuckAt ??= phoneNow();
    return Math.abs(phoneNow() - stuckAt) >= TOO_OLD_MS;
  }
  return {
    /** 근무를 알게 됐을 때 부른다. 그 전에 잰 위치는 이전 근무의 것일 수 있어 보내지 않는다. */
    begin(shiftId: string | undefined) {
      shift = shiftId;
      beganAt = heardAt = phoneNow();
      seq = reserved = 0;
      isLoaded = false;
      stuckAt = null;
      sentAt = measuredAt = -Infinity;
    },
    isSilent: () => !!shift && phoneNow() - heardAt > SILENT_MS,
    push({ lat, lng, accuracy, time }: Omit<Position, 'heading'>) {
      const { shiftId, duty } = current();
      const at = now();
      const every = EVERY_MS[duty];
      const age = Math.max(0, phoneNow() - time);
      if (!shiftId || shiftId !== shift || isBefore(time, beganAt) || at === null || !every || age > TOO_OLD_MS || at - sentAt < every || at - age <= measuredAt) return;
      if (time === fixedAt || isBefore(time, fixedAt) || !reserve(shiftId)) return;
      const data = { seq: seq + 1, recorded_at: new Date(at - age).toISOString(), lat, lng, accuracy_meters: accuracy };
      if (!send({ type: 'driver.location.report', data })) return;
      seq++;
      sentAt = at;
      heardAt = phoneNow();
      measuredAt = at - age;
      fixedAt = time;
    },
  };
}
