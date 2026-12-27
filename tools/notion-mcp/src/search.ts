import { NotionError, type Json, type NotionClient } from "./client.ts";
import { parseId, summarizePage, titleOf } from "./format.ts";
import type { Hub } from "./hub.ts";
import type { Pages } from "./pages.ts";

const SNIPPET_RADIUS = 80;

/** 노션 검색 API는 제목만 찾으므로, 연결된 페이지의 본문을 직접 읽어 찾는다. */
export class Search {
  private cache = new Map<string, { editedTime: string; markdown: string }>();

  constructor(private readonly client: NotionClient, private readonly pages: Pages, private readonly hub: Hub) {}

  async titles(query: string, limit: number, cursor?: string): Promise<Json> {
    const response = await this.client.post("/v1/search", { query, page_size: limit, start_cursor: cursor });
    return {
      results: response.results.map((item: Json) => ({ type: item.object, ...summarizePage(item) })),
      next_cursor: response.has_more ? response.next_cursor : null,
    };
  }

  async contents(query: string, maxPages: number): Promise<Json> {
    const words = query.toLowerCase().split(/\s+/).filter(Boolean);
    return this.scan(maxPages, (markdown, page) => {
      const text = `${titleOf(page)}\n${markdown}`;
      const lower = text.toLowerCase();
      if (!words.every((word) => lower.includes(word))) return undefined;
      const at = Math.max(0, lower.includes(query.toLowerCase()) ? lower.indexOf(query.toLowerCase()) : lower.indexOf(words[0]));
      return text.slice(Math.max(0, at - SNIPPET_RADIUS), at + query.length + SNIPPET_RADIUS).replace(/\s+/g, " ");
    });
  }

  backlinks(pageId: string, maxPages: number): Promise<Json> {
    const compact = pageId.replaceAll("-", "");
    return this.scan(maxPages, (markdown, page) =>
      parseId(page.id) !== pageId && (markdown.includes(compact) || markdown.includes(pageId)) ? "이 페이지를 링크하거나 언급함" : undefined);
  }

  private async scan(maxPages: number, match: (markdown: string, page: Json) => string | undefined): Promise<Json> {
    const internal = await this.hub.internalDataSourceIds();
    const { items, hasMore } = await this.client.collect((start_cursor) =>
      this.client.post("/v1/search", {
        filter: { property: "object", value: "page" }, sort: { timestamp: "last_edited_time", direction: "descending" }, page_size: 100, start_cursor,
      }), 2000);
    const candidates = items.filter((page) => !internal.has(page.parent?.data_source_id));
    let reads = 0;
    const targets = candidates.filter((page) => this.cache.get(page.id)?.editedTime === page.last_edited_time || reads++ < maxPages);
    let unreadable = 0;
    const results = await Promise.all(targets.map(async (page) => {
      const markdown = await this.read(page).catch((error) => {
        if (error instanceof NotionError && [400, 403, 404].includes(error.status)) { unreadable++; return undefined; }
        throw error;
      });
      const snippet = markdown === undefined ? undefined : match(markdown, page);
      return snippet === undefined ? [] : [{ ...summarizePage(page), snippet }];
    }));
    const remaining = candidates.length - targets.length;
    return {
      results: results.flat(), scanned_pages: targets.length - unreadable, total_pages: candidates.length, unreadable_pages: unreadable,
      ...(remaining || hasMore ? { note: `아직 읽지 않은 페이지가 ${remaining}개${hasMore ? " 이상" : ""} 있습니다. 같은 검색을 다시 실행하면 이어서 읽습니다.` } : {}),
    };
  }

  private async read(page: Json): Promise<string> {
    const cached = this.cache.get(page.id);
    if (cached && cached.editedTime === page.last_edited_time) return cached.markdown;
    const { markdown } = await this.pages.readMarkdown(page.id);
    this.cache.set(page.id, { editedTime: page.last_edited_time, markdown });
    return markdown;
  }
}
