import { NotionError, type Json, type NotionClient } from "./client.ts";
import { parseId, summarizePage, titleOf } from "./format.ts";
import type { Hub } from "./hub.ts";
import type { Pages } from "./pages.ts";

const SNIPPET_RADIUS = 80;
const PAGES_PER_CURSOR = 2000;

/** 노션 검색 API는 제목만 찾으므로, 연결된 페이지의 본문을 직접 읽어 찾는다. */
export class Search {
  private cache = new Map<string, { editedTime: string; markdown: string; isComplete: boolean }>();
  private failed = new Map<string, string>(); // 페이지 ID → 읽기에 실패한 때의 수정 시각

  constructor(private readonly client: NotionClient, private readonly pages: Pages, private readonly hub: Hub) {}

  async titles(query: string, limit: number, cursor?: string): Promise<Json> {
    const response = await this.client.post("/v1/search", { query, page_size: limit, start_cursor: cursor });
    return {
      results: response.results.map((item: Json) => ({ type: item.object, ...summarizePage(item) })),
      next_cursor: response.has_more ? response.next_cursor : null,
    };
  }

  async contents(query: string, maxPages: number, cursor?: string): Promise<Json> {
    const words = query.toLowerCase().split(/\s+/).filter(Boolean);
    return this.scan(maxPages, cursor, (markdown, page) => {
      const text = `${titleOf(page)}\n${markdown}`;
      const lower = text.toLowerCase();
      if (!words.every((word) => lower.includes(word))) return undefined;
      const at = Math.max(0, lower.includes(query.toLowerCase()) ? lower.indexOf(query.toLowerCase()) : lower.indexOf(words[0]));
      return text.slice(Math.max(0, at - SNIPPET_RADIUS), at + query.length + SNIPPET_RADIUS).replace(/\s+/g, " ");
    });
  }

  backlinks(pageId: string, maxPages: number, cursor?: string): Promise<Json> {
    const compact = pageId.replaceAll("-", "");
    return this.scan(maxPages, cursor, (markdown, page) =>
      parseId(page.id) !== pageId && (markdown.includes(compact) || markdown.includes(pageId)) ? "이 페이지를 링크하거나 언급함" : undefined);
  }

  private async scan(maxPages: number, cursor: string | undefined, match: (markdown: string, page: Json) => string | undefined): Promise<Json> {
    const internal = await this.hub.internalDataSourceIds();
    const items: Json[] = [];
    let nextCursor = cursor;
    do {
      const response = await this.client.post("/v1/search", {
        filter: { property: "object", value: "page" }, sort: { timestamp: "last_edited_time", direction: "descending" }, page_size: 100, start_cursor: nextCursor,
      });
      items.push(...response.results);
      nextCursor = response.has_more ? response.next_cursor : undefined;
    } while (nextCursor && items.length < PAGES_PER_CURSOR);
    const candidates = items.filter((page) => !internal.has(page.parent?.data_source_id));
    const cached = candidates.filter((page) => this.cache.get(page.id)?.editedTime === page.last_edited_time);
    const unread = candidates.filter((page) => !cached.includes(page));
    // 읽지 못한 페이지가 매번 한도를 써 버리지 않도록 처음 읽는 페이지를 먼저 읽는다
    const hasFailed = (page: Json) => this.failed.get(page.id) === page.last_edited_time;
    const fresh = unread.filter((page) => !hasFailed(page));
    const reading = [...fresh, ...unread.filter(hasFailed)].slice(0, maxPages);
    await Promise.all(reading.map((page) => this.read(page)));

    const results: Json[] = [], incomplete: Json[] = [];
    let scanned = 0;
    for (const page of candidates) {
      const entry = this.cache.get(page.id);
      if (!entry || entry.editedTime !== page.last_edited_time) continue;
      scanned++;
      const snippet = match(entry.markdown, page);
      if (snippet !== undefined) results.push({ ...summarizePage(page), snippet });
      if (!entry.isComplete) incomplete.push({ id: page.id, title: titleOf(page) });
    }
    const remaining = Math.max(0, fresh.length - maxPages);
    const notes = [
      remaining ? `아직 읽지 않은 페이지가 ${remaining}개${nextCursor ? " 이상" : ""} 있습니다. 같은 검색을 다시 실행하면 이어서 읽습니다.` : "",
      !remaining && nextCursor ? "페이지가 더 있습니다. next_cursor를 넣어 다시 실행하면 그다음 페이지를 찾습니다." : "",
      incomplete.length ? "incomplete_pages는 일부 블록을 읽지 못했습니다. 찾는 내용이 그 안에 있을 수 있습니다." : "",
    ].filter(Boolean);
    return {
      results, scanned_pages: scanned, total_pages: candidates.length, unreadable_pages: candidates.filter(hasFailed).length,
      ...(incomplete.length ? { incomplete_pages: incomplete } : {}),
      ...(!remaining && nextCursor ? { next_cursor: nextCursor } : {}),
      ...(notes.length ? { note: notes.join(" ") } : {}),
    };
  }

  private async read(page: Json): Promise<void> {
    try {
      const { markdown, isComplete } = await this.pages.readMarkdown(page.id);
      this.cache.set(page.id, { editedTime: page.last_edited_time, markdown, isComplete });
      this.failed.delete(page.id);
    } catch (error) {
      if (!(error instanceof NotionError) || ![400, 403, 404].includes(error.status)) throw error;
      this.failed.set(page.id, page.last_edited_time);
    }
  }
}
