import { existsSync, readFileSync } from "node:fs";
import { userInfo } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { parseEnv } from "node:util";

export type Config = { token: string; memberName: string; hubPageId: string; baseUrl: string };

const API_BASE_URL = "https://api.notion.com";

/** 비어 있거나 Claude Code가 치환하지 못한 `${이름}` 문자열은 값이 없는 것으로 본다. */
const clean = (value: string | undefined) => {
  const text = (value ?? "").trim();
  return text.startsWith("${") ? "" : text;
};

/** 토큰이 다른 서버로 새지 않도록, 테스트용 주소는 이 컴퓨터(loopback)만 허용한다. */
export function resolveBaseUrl(override: string): string {
  if (!override) return API_BASE_URL;
  const url = new URL(override);
  if (url.protocol === "http:" && ["127.0.0.1", "localhost", "[::1]"].includes(url.hostname)) return url.origin;
  throw new Error("NOTION_API_BASE_URL은 테스트용 로컬 주소만 쓸 수 있습니다.");
}

/** 환경 변수를 먼저 보고, 없으면 저장소 루트의 .env(커밋되지 않음)를 본다. */
export function loadConfig(
  env: Record<string, string | undefined> = process.env,
  repoRoot = join(dirname(fileURLToPath(import.meta.url)), "..", ".."),
): Config {
  const envPath = join(repoRoot, ".env");
  const file: Record<string, string | undefined> = existsSync(envPath) ? parseEnv(readFileSync(envPath, "utf8")) : {};
  const pick = (name: string) => clean(env[name]) || clean(file[name]);
  return {
    token: pick("TEAM_NOTION_TOKEN"),
    memberName: pick("TEAM_NOTION_MEMBER") || userInfo().username,
    hubPageId: pick("TEAM_NOTION_HUB_PAGE_ID"),
    baseUrl: resolveBaseUrl(clean(env.NOTION_API_BASE_URL)),
  };
}
