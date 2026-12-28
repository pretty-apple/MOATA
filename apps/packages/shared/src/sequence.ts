export type StreamEvent = { type: string; data: any; event_id?: string; occurred_at?: string; scope?: string; scope_id?: string; state_version?: number | null };

const REMEMBERED = 200;

const isText = (value: unknown) => typeof value === 'string' && value !== '';

/** 대상과 순서를 믿을 수 있는 상태 이벤트인지. 아니면 화면을 바꾸지 말고 다시 조회할 계기로만 쓴다. */
export const isStateEvent = ({ event_id, type, occurred_at, scope, scope_id, state_version, data }: StreamEvent) =>
  [event_id, type, scope, scope_id].every(isText) && isText(occurred_at) && !Number.isNaN(Date.parse(occurred_at!)) && Number.isInteger(state_version) && state_version! >= 0 && typeof data === 'object' && data !== null && !Array.isArray(data);

/** 두 번 온 이벤트와 이미 조회한 상태보다 오래된 이벤트를 가린다. */
export function createSequence() {
  const ids = new Set<string>();
  const versions = new Map<string, number>();
  const read = (scope: string, scopeId: string, version: number) => {
    const key = `${scope}:${scopeId}`;
    versions.set(key, Math.max(version, versions.get(key) ?? 0));
  };
  return {
    read,
    latest: (scope: string, scopeId: string) => versions.get(`${scope}:${scopeId}`) ?? 0,
    isNew(event: StreamEvent) {
      const { event_id, scope, scope_id, state_version } = event;
      if (state_version != null && !isStateEvent(event)) return true;
      if (event_id) {
        if (ids.has(event_id)) return false;
        ids.add(event_id);
        if (ids.size > REMEMBERED) ids.delete(ids.values().next().value!);
      }
      if (!scope || !scope_id || state_version == null) return true;
      if (state_version <= (versions.get(`${scope}:${scope_id}`) ?? -1)) return false; // 버전은 0부터 센다
      read(scope, scope_id, state_version);
      return true;
    },
  };
}
