import { createClock } from './clock.ts';

export type Tokens = { access_token: string; refresh_token: string; approval_status?: string };
export type Store = { read(): Promise<Tokens | null>; write(tokens: Tokens | null): Promise<void> };
type Method = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
type Options = { body?: unknown; auth?: boolean; accessToken?: string; idempotencyKey?: string; canResend?: () => boolean };

const TIMEOUT_MS = 15_000;
const UPLOAD_TIMEOUT_MS = 90_000;
const CHANGED = '로그인 상태가 바뀌었어요.';
// 같은 키로 다시 보내면 처음 성공 응답을 시각까지 그대로 준다. 그 옛 시각에 맞추면 시계가 뒤로 가므로 이 성공만 시각을 쓰지 않는다
const CONVERSIONS = /^\/customer\/calls\/[^/?]+\/conversions$/;

export class ApiError extends Error {
  status: number;
  code: string;
  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

export type Api = ReturnType<typeof createApi>;

export function createApi({ app, baseUrl, store, fetch: send = fetch }: { app: 'customer' | 'driver'; baseUrl: string; store: Store; fetch?: typeof fetch }) {
  let tokens: Tokens | null = null;
  let login = 0;
  const refreshing = new Map<number, Promise<void>>(); // 로그인마다 따로 갱신한다
  let writing: Promise<void> = Promise.resolve();
  const listeners = new Set<() => void>();
  const clock = createClock();

  async function call<T>(method: Method, path: string, { body, idempotencyKey }: Options, accessToken?: string): Promise<T> {
    const headers: Record<string, string> = {};
    const file = body instanceof FormData;
    if (body !== undefined && !file) headers['Content-Type'] = 'application/json';
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
    if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey;
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), file ? UPLOAD_TIMEOUT_MS : TIMEOUT_MS);
    let status = 0;
    const mine = login;
    const sentAt = clock.tick();
    try {
      const response = await send(`${baseUrl}/api/v1${path}`, { method, headers, body: body === undefined || file ? body : JSON.stringify(body), signal: abort.signal });
      status = response.status;
      const envelope = await response.json();
      const isReplayable = method === 'POST' && response.ok && CONVERSIONS.test(path);
      if (login === mine && !isReplayable) clock.sync(envelope.timestamp, sentAt);
      if (response.ok) return envelope.data;
      throw new ApiError(status, envelope.error ?? 'UNKNOWN', envelope.message ?? '잠시 후 다시 시도해 주세요.');
    } catch (e) {
      if (e instanceof ApiError) throw e;
      throw status ? new ApiError(status, 'UNKNOWN', '잠시 후 다시 시도해 주세요.') : new ApiError(0, 'NETWORK', '인터넷 연결을 확인하고 다시 시도해 주세요.');
    } finally {
      clearTimeout(timer);
    }
  }

  function save(next: Tokens | null): Promise<void> {
    tokens = next;
    writing = writing.catch(() => {}).then(() => store.write(next));
    listeners.forEach((notify) => notify());
    return writing;
  }

  function setTokens(next: Tokens | null): Promise<void> {
    login++;
    return save(next);
  }

  async function refresh(old: Tokens): Promise<void> {
    try {
      const next = await call<Tokens>('POST', `/${app}/auth/tokens`, { body: { refresh_token: old.refresh_token } });
      if (tokens === old) await save(next);
    } catch (e) {
      if (tokens === old && e instanceof ApiError && (e.status === 401 || e.status === 403)) await setTokens(null);
      throw e;
    }
  }

  async function request<T>(method: Method, path: string, options: Options = {}): Promise<T> {
    if (options.auth === false || options.accessToken) return call(method, path, options, options.accessToken);
    const used = tokens;
    const mine = login;
    const check = <V>(data: V): V => {
      if (login !== mine) throw new ApiError(401, 'SESSION_CHANGED', CHANGED);
      return data;
    };
    try {
      return check(await call<T>(method, path, options, used?.access_token));
    } catch (e) {
      if (!(e instanceof ApiError) || e.status !== 401 || !used || login !== mine) throw e;
      if (tokens === used) {
        if (!refreshing.has(mine)) refreshing.set(mine, refresh(used).finally(() => refreshing.delete(mine)));
        await refreshing.get(mine);
      }
      if (!tokens || login !== mine) throw e;
      // 갱신을 기다리는 사이 마감이 지났을 수 있다. 첫 요청은 401이라 서버에 저장되지 않았다
      if (options.canResend?.() === false) throw new ApiError(409, 'NOT_RESENT', '응답 시간이 지났어요.');
      return check(await call<T>(method, path, options, tokens.access_token));
    }
  }

  /** 이 로그인 동안만 쓰는 요청. 계정이 바뀌면 새 계정의 토큰으로 보내지 않고, 늦게 온 성공도 버린다. */
  function inSession(session: number): typeof request {
    const check = () => {
      if (login !== session) throw new ApiError(401, 'SESSION_CHANGED', CHANGED);
    };
    return async (...args) => {
      check();
      return await request<any>(...args).finally(check);
    };
  }

  return {
    request,
    inSession,
    /** 로그인할 때마다 바뀌는 번호. 토큰만 갱신하면 그대로다. */
    getSession: () => login,
    clock,
    setTokens,
    getTokens: () => tokens,
    async load() {
      const mine = login;
      const saved = await store.read();
      if (login === mine) tokens = saved;
    },
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
  };
}
