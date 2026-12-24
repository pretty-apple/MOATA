/** 서버 호출과 로그인 상태. 화면 없이 테스트할 수 있게 React Native에 기대지 않는다. */
export type Tokens = { access_token: string; refresh_token: string; approval_status?: string };
export type Store = { read(): Promise<Tokens | null>; write(tokens: Tokens | null): Promise<void> };
type Method = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
/** accessToken을 주면 저장된 로그인 대신 그 토큰으로 한 번만 보낸다. */
type Options = { body?: unknown; auth?: boolean; accessToken?: string; idempotencyKey?: string };

const TIMEOUT_MS = 15_000;

/** message는 그대로 화면에 보여 줘도 되는 문장이다. code는 명세의 오류 코드다. */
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
  let login = 0; // 로그인·로그아웃할 때마다 바뀐다. 토큰 갱신으로는 바뀌지 않는다
  let refreshing: Promise<void> | null = null;
  let writing: Promise<void> = Promise.resolve();
  const listeners = new Set<() => void>();

  async function call<T>(method: Method, path: string, { body, idempotencyKey }: Options, accessToken?: string): Promise<T> {
    const headers: Record<string, string> = {};
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
    if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey;
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), TIMEOUT_MS);
    let status = 0;
    try {
      const response = await send(`${baseUrl}/api/v1${path}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body), signal: abort.signal });
      status = response.status;
      const envelope = await response.json();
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
    writing = writing.catch(() => {}).then(() => store.write(next)); // 저장 순서가 뒤바뀌지 않게 줄을 세운다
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
      if (tokens === old) await save(next); // 기다리는 사이에 로그아웃했으면 되살리지 않는다
    } catch (e) {
      // 통신 오류나 서버 오류로는 로그아웃하지 않는다
      if (tokens === old && e instanceof ApiError && (e.status === 401 || e.status === 403)) await setTokens(null);
      throw e;
    }
  }

  async function request<T>(method: Method, path: string, options: Options = {}): Promise<T> {
    if (options.auth === false || options.accessToken) return call(method, path, options, options.accessToken);
    const used = tokens;
    const mine = login;
    try {
      return await call(method, path, options, used?.access_token);
    } catch (e) {
      if (!(e instanceof ApiError) || e.status !== 401 || !used || login !== mine) throw e;
      if (tokens === used) {
        refreshing ??= refresh(used).finally(() => (refreshing = null));
        await refreshing;
      }
      if (!tokens || login !== mine) throw e; // 그사이 다른 계정으로 로그인했으면 그 계정으로 보내지 않는다
      return call(method, path, options, tokens.access_token);
    }
  }

  return {
    request,
    setTokens,
    getTokens: () => tokens,
    load: async () => void (tokens = await store.read()),
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => void listeners.delete(notify);
    },
  };
}
