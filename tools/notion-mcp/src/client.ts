import type { Config } from "./config.ts";

export type Json = any;
export const NOTION_VERSION = "2026-12-01";
const MAX_ATTEMPTS = 5;
const MAX_WAIT_MS = 60_000;
const MAX_CONCURRENT = 3;

export class NotionError extends Error {
  constructor(readonly status: number, readonly code: string, readonly detail: string, readonly path = "") {
    super(explain(status, code, detail, path));
  }
}

/** 노션 오류를 원인과 해결 방법이 있는 한국어 문장으로 바꾼다. */
export function explain(status: number, code: string, detail: string, path = ""): string {
  const why = (() => {
    if (code === "missing_token")
      return "노션 토큰이 없습니다. 저장소 루트의 .env에 TEAM_NOTION_TOKEN=받은토큰 을 넣고 Claude Code를 다시 시작하세요. 토큰을 채팅에 붙여넣지 마세요.";
    if (code === "network_error")
      return "노션 서버에 연결하지 못했습니다. 인터넷 연결을 확인하세요. 쓰기 작업이었다면 이미 반영됐을 수 있으니 페이지를 먼저 읽어 확인하세요.";
    if (status === 401) return "토큰이 틀렸거나 재발급되어 만료됐습니다. 노션 소유자에게 현재 토큰을 확인하세요.";
    if (status === 403 && /block limit/i.test(detail)) return "워크스페이스의 블록 한도를 넘었습니다. 노션 요금제를 확인하세요.";
    if (status === 403) {
      const need = path.includes("/comments") ? "Read comments / Insert comments"
        : path.includes("/users") ? "User information"
        : "Read / Update / Insert content";
      return `통합에 권한이 없습니다. 소유자가 노션 개발자 포털 → 해당 통합 → Configuration에서 ${need} 권한을 켜야 합니다.`;
    }
    if (status === 404)
      return "대상을 찾지 못했습니다. ID가 틀렸거나 통합에 연결되지 않은 페이지입니다. 소유자가 그 페이지(또는 상위 페이지)의 ••• → 연결에서 통합을 추가해야 합니다.";
    if (status === 409) return "다른 수정과 겹쳤습니다. 페이지를 다시 읽고 시도하세요.";
    if (status === 429) return "호출 한도를 넘었습니다. 이 한도는 팀 전체가 나눠 씁니다. 1분 뒤 다시 시도하세요.";
    if (status === 503 && /saved/i.test(detail)) return "변경은 저장됐지만 응답이 늦었습니다. 다시 쓰지 말고 페이지를 읽어 확인하세요.";
    if (status >= 500) return "노션 서버 오류입니다. 쓰기 작업이었다면 이미 반영됐을 수 있으니 먼저 읽어 확인하세요.";
    if (status === 400) return "요청 내용이 노션 형식과 맞지 않습니다. 아래 원문을 보고 값을 고치세요.";
    return "노션 요청이 실패했습니다.";
  })();
  return `${why}\n(노션 응답: ${status || "-"} ${code} ${detail})`.trim();
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

export class NotionClient {
  private active = 0;
  private waiting: (() => void)[] = [];

  constructor(readonly config: Config, private readonly wait: (ms: number) => Promise<unknown> = sleep) {}

  get = (path: string, query?: Json) => this.request("GET", path, { query });
  post = (path: string, body: Json = {}, query?: Json) => this.request("POST", path, { body, query });
  patch = (path: string, body: Json) => this.request("PATCH", path, { body });
  delete = (path: string) => this.request("DELETE", path, {});
  upload = (path: string, form: FormData) => this.request("POST", path, { form });

  /** next_cursor를 따라가며 최대 limit개를 모은다. */
  async collect(fetchPage: (cursor?: string) => Promise<Json>, limit = 1000): Promise<{ items: Json[]; hasMore: boolean }> {
    const items: Json[] = [];
    let cursor: string | undefined;
    do {
      const page = await fetchPage(cursor);
      items.push(...page.results);
      cursor = page.has_more ? page.next_cursor : undefined;
    } while (cursor && items.length < limit);
    return { items: items.slice(0, limit), hasMore: Boolean(cursor) || items.length > limit };
  }

  private async request(method: string, path: string, options: { query?: Json; body?: Json; form?: FormData }): Promise<Json> {
    if (!this.config.token) throw new NotionError(0, "missing_token", "");
    if (this.active >= MAX_CONCURRENT) await new Promise<void>((resolve) => this.waiting.push(resolve));
    else this.active++;
    try {
      return await this.send(method, path, options);
    } finally {
      const next = this.waiting.shift();
      if (next) next();
      else this.active--;
    }
  }

  private async send(method: string, path: string, { query, body, form }: { query?: Json; body?: Json; form?: FormData }): Promise<Json> {
    const url = new URL(this.config.baseUrl + path);
    for (const [name, value] of Object.entries(query ?? {}))
      for (const item of Array.isArray(value) ? value : [value]) if (item !== undefined) url.searchParams.append(name, String(item));
    const isIdempotent = method === "GET" || method === "DELETE";

    for (let attempt = 1; ; attempt++) {
      let response: Response;
      try {
        response = await fetch(url, {
          method,
          redirect: "error",
          signal: AbortSignal.timeout(90_000),
          headers: {
            Authorization: `Bearer ${this.config.token}`,
            "Notion-Version": NOTION_VERSION,
            ...(form ? {} : { "Content-Type": "application/json" }),
          },
          body: form ?? (body === undefined ? undefined : JSON.stringify(body)),
        });
      } catch (error) {
        if (isIdempotent && attempt < MAX_ATTEMPTS) {
          await this.wait(500 * 2 ** attempt);
          continue;
        }
        throw new NotionError(0, "network_error", (error as Error).message, path);
      }
      const text = await response.text();
      let data: Json;
      try { data = text ? JSON.parse(text) : {}; } catch { data = { message: text.slice(0, 300) }; }
      if (response.ok) return data;

      // 쓰기는 5xx에서 이미 반영됐을 수 있어 재시도하지 않는다. 429/529는 처리 전에 거절된 것이라 안전하다.
      const canRetry = (response.status === 429 && data.code !== "public_api_request_blocked") || response.status === 529 || (isIdempotent && response.status >= 500);
      const retryAfter = Number(response.headers.get("retry-after"));
      const waitMs = retryAfter > 0 ? retryAfter * 1000 : 500 * 2 ** attempt;
      if (!canRetry || attempt >= MAX_ATTEMPTS || waitMs > MAX_WAIT_MS) {
        const guidance = data.additional_data?.retry_guidance;
        throw new NotionError(response.status, data.code ?? "error", [data.message, guidance && JSON.stringify(guidance)].filter(Boolean).join(" "), path);
      }
      await this.wait(waitMs);
    }
  }
}
