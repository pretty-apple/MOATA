import { NotionError, type Json, type NotionClient } from "./client.ts";
import { parseId } from "./format.ts";

const MARKDOWN_VERSION = "v2";
const MAX_SUBTREES = 20;

export type PageMarkdown = { markdown: string; isComplete: boolean; notes: string[] };

export class Pages {
  constructor(private readonly client: NotionClient) {}

  retrieve = (pageId: string) => this.client.get(`/v1/pages/${pageId}`);
  update = (pageId: string, body: Json) => this.client.patch(`/v1/pages/${pageId}`, body);

  async readMarkdown(pageId: string): Promise<PageMarkdown> {
    const read = (id: string) => this.client.get(`/v1/pages/${id}/markdown`, { markdown_version: MARKDOWN_VERSION });
    const page = await read(pageId);
    const notes: string[] = [];
    let extra = "";
    for (const blockId of page.unknown_block_ids.slice(0, MAX_SUBTREES)) {
      try {
        extra += `\n\n<!-- 따로 불러온 블록 ${blockId} -->\n${(await read(blockId)).markdown}`;
      } catch (error) {
        if (!(error instanceof NotionError)) throw error;
        notes.push(`블록 ${blockId}은 통합에 연결되지 않았거나 API가 지원하지 않아 읽지 못했습니다.`);
      }
    }
    if (page.unknown_block_ids.length > MAX_SUBTREES) notes.push(`읽지 않은 블록이 ${page.unknown_block_ids.length - MAX_SUBTREES}개 더 있습니다.`);
    return { markdown: page.markdown + extra, isComplete: !page.truncated && page.unknown_block_ids.length === 0, notes };
  }

  editMarkdown = (pageId: string, command: string, args: Json) =>
    this.client.patch(`/v1/pages/${pageId}/markdown`, { type: command, [command]: args, markdown_version: MARKDOWN_VERSION });

  create = (body: Json) => this.client.post("/v1/pages", body.markdown === undefined ? body : { ...body, markdown_version: MARKDOWN_VERSION });

  /** 데이터 소스 ID와 데이터베이스 ID를 모두 받아 데이터 소스를 돌려준다. */
  async dataSource(input: string): Promise<Json> {
    const id = parseId(input);
    try {
      return await this.client.get(`/v1/data_sources/${id}`);
    } catch (error) {
      // 데이터베이스 ID를 이 주소로 보내면 400 또는 404가 온다
      if (!(error instanceof NotionError) || ![400, 404].includes(error.status)) throw error;
    }
    const database = await this.client.get(`/v1/databases/${id}`);
    if (database.data_sources.length !== 1)
      throw new Error(`데이터 소스가 ${database.data_sources.length}개입니다. 하나를 골라 ID를 넣으세요: ${database.data_sources.map((each: Json) => `${each.name} (${each.id})`).join(", ")}`);
    return this.client.get(`/v1/data_sources/${database.data_sources[0].id}`);
  }

  /** 2026-12-01 버전은 filter_properties를 주지 않으면 제목만 돌려주므로 필요한 속성을 모두 적는다. */
  query(dataSource: Json, body: Json, properties = Object.keys(dataSource.properties)): Promise<Json> {
    const ids = properties.map((name) => {
      const property = dataSource.properties[name];
      if (!property) throw new Error(`"${name}" 속성이 없습니다. 있는 속성: ${Object.keys(dataSource.properties).join(", ")}`);
      return decodeURIComponent(property.id);
    });
    return this.client.post(`/v1/data_sources/${dataSource.id}/query`, body, { filter_properties: ids });
  }
}

export function countMatches(text: string, part: string): number {
  return part ? text.split(part).length - 1 : 0;
}

/** 복제할 때 하위 페이지가 원본에서 옮겨지지 않도록 링크로 바꾼다. */
export function detachReferences(markdown: string): { markdown: string; notes: string[] } {
  const notes: string[] = [];
  let result = markdown.replace(/<(page|database|folder)\b([^>]*?)(?:\/>|>([\s\S]*?)<\/\1>)/g, (_all, tag: string, attributes: string, label = "") => {
    const url = attributes.match(/\burl="([^"]*)"/)?.[1];
    notes.push(`하위 ${tag} "${label || url}"는 복제하지 않고 링크로 넣었습니다.`);
    return url ? `<mention url="${url}"${tag === "database" ? ' type="database"' : ""}>${label}</mention>` : label;
  });
  result = result.replace(/<(synced-block|custom-block)\b([^>]*?)\surl="[^"]*"/g, "<$1$2");
  return { markdown: result, notes };
}
