export type Limits = { walk_limit_minutes: number | null; wait_limit_minutes: number | null; detour_limit_minutes: number | null; max_size: number | null };
export type LimitName = keyof Limits;
export type LimitChanges = Partial<Record<LimitName, number>>;
export type Preferences = Limits & { taxi_type: string | null; gender_rule: string | null };

type Client = { request<T>(method: 'GET' | 'PATCH', path: string, options?: { body?: unknown; idempotencyKey?: string }): Promise<T> };

const PREFERENCES = '/customer/me/pool-preferences';

// 쓰기의 응답은 처리한 때의 기록이라 화면 상태로 쓰지 않는다. 그래서 돌려주는 형식을 정하지 않는다
export const createPoolApi = (client: Client) => ({
  readPreferences: () => client.request<Preferences>('GET', PREFERENCES),
  savePreferences: (changes: LimitChanges, idempotencyKey: string) => client.request<unknown>('PATCH', PREFERENCES, { body: changes, idempotencyKey }),
});
