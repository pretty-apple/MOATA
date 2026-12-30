import type { Json, NotionClient } from "./client.ts";
import { fromProperty, parseId, plainText, richText, titleOf, toPropertySchema } from "./format.ts";

export type HubKind = "history" | "suggestions" | "calendar";

const HUB_TITLE = "Claude 작업 공간 (MCP)";
const DATABASES: Record<HubKind, { title: string; properties: Record<string, Json> }> = {
  history: {
    title: "MCP 변경 기록",
    properties: { 제목: "title", "페이지 ID": "rich_text", 페이지: "url", 작업: "rich_text", 작성자: "rich_text", 시각: "created_time" },
  },
  suggestions: {
    title: "MCP 수정 제안",
    properties: {
      제목: "title", "페이지 ID": "rich_text", 페이지: "url", 이유: "rich_text", 제안자: "rich_text", 처리자: "rich_text",
      상태: { type: "select", options: [{ name: "대기", color: "yellow" }, { name: "반영 중", color: "orange" }, { name: "수락", color: "green" }, { name: "거절", color: "red" }] },
      "토론 ID": "rich_text", "반영 정보": "rich_text", 시각: "created_time",
    },
  },
  calendar: {
    title: "MCP 팀 일정",
    properties: {
      일정: "title", 날짜: "date", 참석자: "rich_text", 장소: "rich_text", 메모: "rich_text", 등록자: "rich_text",
      상태: { type: "select", options: [{ name: "예정", color: "blue" }, { name: "취소", color: "gray" }] },
    },
  },
};

export const NOT_SET_UP = "팀 작업 공간이 아직 없습니다. notion-setup-team-space를 팀 페이지 주소와 함께 한 번 실행하세요.";

/** 변경 기록, 수정 제안, 팀 일정을 담는 노션 데이터베이스. 레포가 아니라 노션에 두어 팀원이 함께 쓴다. */
export class Hub {
  private found = new Map<HubKind, Json>();

  constructor(private readonly client: NotionClient) {}

  async find(kind: HubKind): Promise<Json | undefined> {
    const cached = this.found.get(kind);
    if (cached) return cached;
    const { title } = DATABASES[kind];
    const { hubPageId } = this.client.config;
    let id: string | undefined;
    if (hubPageId) {
      const { items } = await this.client.collect((start_cursor) =>
        this.client.get(`/v1/blocks/${parseId(hubPageId)}/children`, { start_cursor, page_size: 100 }));
      const block = items.find((each) => each.type === "child_database" && each.child_database.title === title);
      if (block) id = (await this.client.get(`/v1/databases/${block.id}`)).data_sources[0]?.id;
    } else {
      const { results } = await this.client.post("/v1/search", { query: title, filter: { property: "object", value: "data_source" }, page_size: 50 });
      // 두 명이 동시에 만들었더라도 모두 같은 것을 고르도록 가장 먼저 만든 것을 쓴다
      const matches = results.filter((each: Json) => titleOf(each) === title && !each.in_trash);
      id = matches.sort((a: Json, b: Json) => String(a.created_time).localeCompare(String(b.created_time)))[0]?.id;
    }
    if (!id) return undefined;
    const dataSource = await this.client.get(`/v1/data_sources/${id}`);
    this.found.set(kind, dataSource);
    return dataSource;
  }

  async need(kind: HubKind): Promise<Json> {
    const dataSource = await this.find(kind);
    if (!dataSource) throw new Error(NOT_SET_UP);
    return dataSource;
  }

  async setup(parentPageId: string): Promise<Json> {
    const kinds = Object.keys(DATABASES) as HubKind[];
    const missing: HubKind[] = [];
    for (const kind of kinds) if (!(await this.find(kind))) missing.push(kind);

    const created: string[] = [];
    let hub: Json;
    if (missing.length) {
      const configured = this.client.config.hubPageId;
      const hubId = configured ? parseId(configured) : (await this.claim(parentPageId, "child_page", HUB_TITLE, "pages", {
        parent: { type: "page_id", page_id: parentPageId },
        icon: { type: "emoji", emoji: "🗂️" },
        properties: { title: { title: richText(HUB_TITLE) } },
        markdown: "Claude MCP가 쓰는 공간입니다. 변경 기록, 수정 제안, 팀 일정을 보관합니다. **데이터베이스 이름과 속성은 바꾸지 마세요.**",
        markdown_version: "v2",
      })).id;
      hub = await this.client.get(`/v1/pages/${hubId}`);
      for (const kind of missing) {
        const { title, properties } = DATABASES[kind];
        const claimed = await this.claim(hubId, "child_database", title, "databases", {
          parent: { type: "page_id", page_id: hubId },
          title: richText(title),
          initial_data_source: { properties: Object.fromEntries(Object.entries(properties).map(([name, schema]) => [name, toPropertySchema(schema)])) },
        });
        const database = await this.client.get(`/v1/databases/${claimed.id}`);
        this.found.set(kind, await this.client.get(`/v1/data_sources/${database.data_sources[0].id}`));
        if (claimed.isMine) created.push(title);
      }
    }
    if (!(await this.hasCalendarView())) {
      const calendar = await this.need("calendar");
      await this.client.post("/v1/views", {
        database_id: calendar.parent.database_id, data_source_id: calendar.id, name: "달력", type: "calendar",
        configuration: { type: "calendar", date_property_id: calendar.properties["날짜"].id },
      });
      created.push("달력 보기");
    }
    if (!created.length) return { status: "이미 준비되어 있습니다.", databases: kinds.map((kind) => DATABASES[kind].title) };
    return { status: "만들었습니다.", hub_page_id: hub?.id, url: hub?.url, created };
  }

  /**
   * 상위 페이지 안에서 이름이 같은 첫 번째 것을 쓴다. 없으면 만들고 목록을 다시 읽는다.
   * 새것은 목록 끝에 붙으므로 두 명이 동시에 만들어도 같은 것을 고른다. 늦은 쪽은 방금 만든 빈 것을 치운다.
   */
  private async claim(parentId: string, type: "child_page" | "child_database", title: string, kind: "pages" | "databases", body: Json): Promise<{ id: string; isMine: boolean }> {
    const list = async (): Promise<string[]> => {
      const { items } = await this.client.collect((start_cursor) => this.client.get(`/v1/blocks/${parentId}/children`, { start_cursor, page_size: 100 }), Infinity);
      return items.filter((block) => block.type === type && block[type].title === title).map((block) => block.id);
    };
    const [existing] = await list();
    if (existing) return { id: existing, isMine: false };
    const { id } = await this.client.post(`/v1/${kind}`, body);
    // 목록 반영이 늦을 수 있어, 방금 만든 것이 보일 때까지 기다린 뒤에 고른다
    let ids = await list();
    for (let attempt = 1; !ids.includes(id) && attempt <= 5; attempt++) {
      await this.client.wait(attempt * 1000);
      ids = await list();
    }
    if (!ids.includes(id)) throw new Error(`"${title}"을(를) 만들었지만 노션 목록에 아직 나타나지 않습니다. 잠시 뒤 notion-setup-team-space를 다시 실행하면 이어서 준비합니다.`);
    const winner = ids[0];
    if (winner !== id) await this.client.patch(`/v1/${kind}/${id}`, { in_trash: true });
    return { id: winner, isMine: winner === id };
  }

  async hasCalendarView(): Promise<boolean> {
    const calendar = await this.need("calendar");
    const { items } = await this.client.collect((start_cursor) => this.client.get("/v1/views", { data_source_id: calendar.id, start_cursor, page_size: 100 }));
    for (const { id } of items) if ((await this.client.get(`/v1/views/${id}`)).type === "calendar") return true;
    return false;
  }

  /** 작업 공간 자체의 기록은 전체 검색 결과에서 뺀다. */
  async internalDataSourceIds(): Promise<Set<string>> {
    const found = await Promise.all([this.find("history"), this.find("suggestions")]);
    return new Set(found.flatMap((each) => (each ? [each.id] : [])));
  }
}

/** 기록 페이지의 코드 블록에 원문을 글자 그대로 저장한다. */
export const codeBlock = (chunks: string[], language: string): Json => ({
  type: "code", code: { language, rich_text: chunks.map((content) => ({ type: "text", text: { content } })) },
});

export async function readCodeBlocks(client: NotionClient, pageId: string): Promise<{ language: string; text: string }[]> {
  const { items } = await client.collect((start_cursor) => client.get(`/v1/blocks/${pageId}/children`, { start_cursor, page_size: 100 }));
  return items.filter((block) => block.type === "code").map((block) => ({ language: block.code.language, text: plainText(block.code.rich_text) }));
}

export const readRow = (page: Json): Record<string, Json> =>
  Object.fromEntries(Object.entries(page.properties as Record<string, Json>).map(([name, property]) => [name, fromProperty(property)]));
