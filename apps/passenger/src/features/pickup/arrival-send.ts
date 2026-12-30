import { ApiError, type Api } from '@moata/shared/src/api.ts';

import { arrivalBody } from './actions.ts';

type Command = { minutes: number | null; key: string; body: ReturnType<typeof arrivalBody>; running?: Promise<void> };
type Send = {
  request: Api['request']; session: number; callId: string; proposalId: string | null;
  /** null이면 도착 예정 시각을 묻고, 숫자면 그만큼 뒤에 도착한다고 답한다. */
  minutes: number | null;
  now: () => number | null;
  /** 누른 화면이 그대로인지. */
  isCurrent: () => boolean;
};

/** 서버가 저장하지 않았다고 확실히 답한 경우. 같은 키를 다시 쓸 이유가 없다. */
const isRejected = (e: unknown) => e instanceof ApiError && [400, 403, 404, 409, 422].includes(e.status) &&
  !['IDEMPOTENCY_KEY_REUSED', 'NOT_RESENT'].includes(e.code); // NOT_RESENT는 앞선 시도가 저장됐는지 말해 주지 않는다

/** 이 배정의 연락 화면을 더 믿을 수 없는 거절. */
const GONE = ['NOT_CALL_MEMBER', 'CALL_NOT_FOUND', 'ASSIGNMENT_NOT_READY', 'CONTACT_NOT_ALLOWED', 'UNKNOWN_ASSIGNMENT'];
export const needsRecheck = (e: unknown) => e instanceof ApiError && GONE.includes(e.code);

/** 시간대가 있는 ISO 일시의 초. 모양이 다르거나 없는 날짜면 NaN이다. */
function seconds(at: unknown) {
  const found = typeof at === 'string' && /^(\d{4}-\d\d-\d\d)T([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?(Z|[+-]\d\d:\d\d)$/.exec(at);
  const day = found && new Date(found[1] + 'T00:00:00Z');
  if (!day || Number.isNaN(day.getTime()) || day.toISOString().slice(0, 10) !== found[1]) return NaN;
  return Math.floor(Date.parse(at as string) / 1000);
}

function isSaved(data: unknown, body: Command['body']) {
  const saved = data as { arrival_update_id?: unknown; type?: unknown; sent_at?: unknown; expected_arrival_at?: unknown } | null | undefined;
  return !!saved && typeof saved.arrival_update_id === 'string' && !!saved.arrival_update_id.trim() && saved.type === body.type &&
    !Number.isNaN(seconds(saved.sent_at)) &&
    (body.expected_arrival_at ? seconds(saved.expected_arrival_at) === seconds(body.expected_arrival_at) : saved.expected_arrival_at === null);
}

/**
 * 도착 연락을 보낸다. 결과를 확인하지 못한 명령은 로그인·호출·배정별로 남겨, 다시 누르면 같은 키와 본문을 보낸다.
 * 화면이 다시 그려져도 남아야 해서 화면 밖에 둔다.
 */
export function createArrivalSender(newKey: () => string) {
  const commands = new Map<string, Command>();

  /** 저장을 확인했고 누른 화면이 그대로면 true. */
  async function send({ request, session, callId, proposalId, minutes, now, isCurrent }: Send) {
    // 서버는 호출의 지금 배정으로 보낸다. 배정이 바뀐 화면에서는 보내지 않는다.
    if (!isCurrent()) return false;
    // 어느 배정인지 모르면 남긴 명령을 다른 배정에 다시 쓸 수 있다.
    if (typeof proposalId !== 'string' || !proposalId.trim()) throw new ApiError(0, 'UNKNOWN_ASSIGNMENT', '배차를 확인하지 못했어요. 다시 확인해 주세요.');
    const slot = JSON.stringify([session, callId, proposalId, minutes === null ? 'ASK' : 'REPLY']);
    let command = commands.get(slot);
    if (command && command.minutes !== minutes) command = undefined; // 다른 시각을 고르면 새 답이다
    if (command && !command.running && command.body.expected_arrival_at) {
      const at = now();
      // 시각을 모르면 지났는지 판단할 수 없다. 결과를 모르는 답은 버리지 않는다.
      if (at === null) throw new ApiError(0, 'CLOCK_UNKNOWN', '시각을 확인하는 중이에요. 잠시 뒤 다시 눌러 주세요.');
      if (Date.parse(command.body.expected_arrival_at) <= at) {
        commands.delete(slot);
        throw new ApiError(409, 'ARRIVAL_TIME_PASSED', '알리려던 도착 시각이 지났어요. 다시 눌러 알려 주세요.');
      }
    }
    if (!command) commands.set(slot, (command = { minutes, key: newKey(), body: arrivalBody(minutes, now()) }));
    const mine = command;
    const forget = () => { if (commands.get(slot) === mine) commands.delete(slot); };
    /** 인증을 갱신하는 사이에 화면이 바뀌거나 답의 시각이 지날 수 있다. */
    const canResend = () => {
      const { expected_arrival_at: expected } = mine.body;
      const at = now();
      return isCurrent() && (!expected || (at !== null && Date.parse(expected) > at));
    };

    mine.running ??= (async () => {
      try {
        const data = await request('POST', `/customer/calls/${encodeURIComponent(callId)}/arrival-updates`, { body: mine.body, idempotencyKey: mine.key, canResend });
        if (!isSaved(data, mine.body)) throw new ApiError(0, 'INVALID_ARRIVAL', '보냈는지 확인하지 못했어요. 다시 누르면 같은 내용을 보내요.');
        forget();
      } catch (e) {
        if (isRejected(e)) forget();
        throw e;
      } finally {
        mine.running = undefined;
      }
    })();
    await mine.running;
    return isCurrent();
  }

  return { send };
}
