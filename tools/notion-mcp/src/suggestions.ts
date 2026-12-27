import type { Json, NotionClient } from "./client.ts";
import { chunkText, escapeMarkdown, richText, titleOf } from "./format.ts";
import type { History } from "./history.ts";
import { codeBlock, readCodeBlocks, readRow, type Hub } from "./hub.ts";
import { countMatches, type Pages } from "./pages.ts";

/** 공개 API에 수정 제안이 없어, 제안을 노션에 저장하고 수락할 때 실제로 고친다. */
export class Suggestions {
  constructor(private readonly client: NotionClient, private readonly pages: Pages, private readonly hub: Hub, private readonly history: History) {}

  async create(pageId: string, oldText: string, newText: string, reason: string): Promise<Json> {
    const dataSource = await this.hub.need("suggestions");
    const [page, content] = await Promise.all([this.pages.retrieve(pageId), this.pages.readMarkdown(pageId)]);
    requireSingleMatch(content.markdown, oldText);
    const member = this.client.config.memberName;
    const saved = await this.pages.create({
      parent: { type: "data_source_id", data_source_id: dataSource.id },
      properties: {
        제목: { title: richText(titleOf(page)) }, "페이지 ID": { rich_text: richText(pageId) }, 페이지: { url: page.url },
        이유: { rich_text: richText(reason) }, 제안자: { rich_text: richText(member) }, 상태: { select: { name: "대기" } },
      },
      children: [codeBlock(chunkText(JSON.stringify({ oldText, newText })), "json")],
    });
    const preview = (text: string) => escapeMarkdown(text.length > 300 ? `${text.slice(0, 300)}…` : text) || "(삭제)";
    let warning: string | undefined;
    try {
      const comment = await this.client.post("/v1/comments", {
        parent: { type: "page_id", page_id: pageId },
        markdown: `✏️ **수정 제안** (${escapeMarkdown(member)})\\\n이전: ${preview(oldText)}\\\n이후: ${preview(newText)}${reason ? `\\\n이유: ${escapeMarkdown(reason)}` : ""}\\\n제안 ID: ${saved.id}`,
        markdown_version: "v2", display_name: { type: "custom", custom: { name: `${member} (Claude)` } },
      });
      await this.pages.update(saved.id, { properties: { "토론 ID": { rich_text: richText(comment.discussion_id) } } });
    } catch (error) {
      warning = `제안은 저장했지만 페이지에 댓글로 알리지 못했습니다. ${(error as Error).message}`;
    }
    return { status: "제안했습니다. 페이지 본문은 아직 바뀌지 않았습니다.", suggestion_id: saved.id, warning };
  }

  async list(pageId: string | undefined, status: string): Promise<Json[]> {
    const dataSource = await this.hub.need("suggestions");
    const conditions: Json[] = [];
    if (pageId) conditions.push({ property: "페이지 ID", rich_text: { equals: pageId } });
    if (status !== "전체") conditions.push({ property: "상태", select: { equals: status } });
    const { results } = await this.pages.query(dataSource, {
      ...(conditions.length ? { filter: { and: conditions } } : {}),
      sorts: [{ timestamp: "created_time", direction: "descending" }], page_size: 25,
    });
    return Promise.all(results.map(async (page: Json) => {
      const row = readRow(page);
      return {
        suggestion_id: page.id, page: row["제목"], page_url: row["페이지"], status: row["상태"], by: row["제안자"],
        reason: row["이유"], resolved_by: row["처리자"] || undefined, ...(await this.change(page.id)),
      };
    }));
  }

  async resolve(suggestionId: string, accept: boolean): Promise<Json> {
    const row = readRow(await this.pages.retrieve(suggestionId));
    if (row["상태"] !== "대기") throw new Error(`이미 처리된 제안입니다. (상태: ${row["상태"] ?? "수정 제안이 아님"})`);
    const pageId: string = row["페이지 ID"];
    let backup: Json = {};
    let warnings: Json;
    if (accept) {
      const { oldText, newText } = await this.change(suggestionId);
      requireSingleMatch((await this.pages.readMarkdown(pageId)).markdown, oldText);
      backup = await this.history.save(pageId, "수정 제안 수락");
      warnings = (await this.pages.editMarkdown(pageId, "update_content", { content_updates: [{ old_str: oldText, new_str: newText }] })).warnings;
    }
    const status = accept ? "수락" : "거절";
    const member = this.client.config.memberName;
    await this.pages.update(suggestionId, { properties: { 상태: { select: { name: status } }, 처리자: { rich_text: richText(member) } } });
    let commentWarning: string | undefined;
    if (row["토론 ID"])
      await this.client.post("/v1/comments", {
        discussion_id: row["토론 ID"], markdown: `${accept ? "✅" : "❌"} ${status}: ${escapeMarkdown(member)}`, markdown_version: "v2",
        display_name: { type: "custom", custom: { name: `${member} (Claude)` } },
      }).catch((error: Error) => { commentWarning = `처리는 끝났지만 댓글을 남기지 못했습니다. ${error.message}`; });
    return { status: `${status}했습니다.`, page_id: pageId, undo_version_id: backup.version_id, warnings: [backup.warning, commentWarning, ...(warnings ?? [])].filter(Boolean) };
  }

  private async change(suggestionId: string): Promise<{ oldText: string; newText: string }> {
    const blocks = await readCodeBlocks(this.client, suggestionId);
    try { return JSON.parse(blocks.map((block) => block.text).join("")); }
    catch { throw new Error(`제안 ${suggestionId}의 내용을 읽을 수 없습니다. 제안 페이지가 수정된 것 같습니다.`); }
  }
}

function requireSingleMatch(markdown: string, text: string) {
  const count = countMatches(markdown, text);
  if (count === 0) throw new Error("바꿀 문장이 페이지에 없습니다. 그 사이 내용이 바뀌었을 수 있으니 페이지를 다시 읽으세요.");
  if (count > 1) throw new Error(`바꿀 문장이 ${count}곳에 있습니다. 앞뒤 내용을 더 넣어 한 곳만 가리키게 하세요.`);
}
