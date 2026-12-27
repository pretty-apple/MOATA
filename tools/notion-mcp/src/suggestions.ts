import { createHash } from "node:crypto";
import { NotionError, type Json, type NotionClient } from "./client.ts";
import { chunkText, escapeMarkdown, richText, titleOf } from "./format.ts";
import type { History } from "./history.ts";
import { codeBlock, readCodeBlocks, readRow, type Hub } from "./hub.ts";
import { countMatches, type Pages } from "./pages.ts";

/** 반영 전후의 본문 해시. 중간에 끊겨도 본문에 이미 반영됐는지 알 수 있다. */
type Applying = { before: string; after: string; version_id?: string };
const hash = (text: string) => createHash("sha256").update(text).digest("hex");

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

  async list(pageId: string | undefined, status: string, cursor?: string): Promise<Json> {
    const dataSource = await this.hub.need("suggestions");
    const conditions: Json[] = [];
    if (pageId) conditions.push({ property: "페이지 ID", rich_text: { equals: pageId } });
    const statuses = status === "대기" ? ["대기", "반영 중"] : [status]; // 반영하다 끊긴 제안도 처리할 일로 보여준다
    if (status !== "전체") conditions.push({ or: statuses.map((equals) => ({ property: "상태", select: { equals } })) });
    const { results, has_more, next_cursor } = await this.pages.query(dataSource, {
      ...(conditions.length ? { filter: { and: conditions } } : {}),
      sorts: [{ timestamp: "created_time", direction: "descending" }], page_size: 25, start_cursor: cursor,
    });
    const suggestions = await Promise.all(results.map(async (page: Json) => {
      const row = readRow(page);
      return {
        suggestion_id: page.id, page: row["제목"], page_url: row["페이지"], status: row["상태"], by: row["제안자"],
        reason: row["이유"], resolved_by: row["처리자"] || undefined, ...(await this.change(page.id)),
      };
    }));
    return { suggestions, next_cursor: has_more ? next_cursor : null };
  }

  async resolve(suggestionId: string, accept: boolean): Promise<Json> {
    const row = readRow(await this.pages.retrieve(suggestionId));
    if (row["상태"] !== "대기" && row["상태"] !== "반영 중") throw new Error(`이미 처리된 제안입니다. (상태: ${row["상태"] ?? "수정 제안이 아님"})`);
    const pageId: string = row["페이지 ID"];
    const member = this.client.config.memberName;
    const interrupted = row["상태"] === "반영 중" ? await this.checkInterrupted(pageId, row["반영 정보"]) : undefined;
    if (interrupted?.isApplied && !accept) throw new Error(`이 제안은 이미 본문에 반영됐습니다. accept로 마무리한 뒤, 되돌리려면 버전 ${interrupted.version_id ?? "(저장된 버전 없음)"}을 쓰세요.`);

    let versionId = interrupted?.version_id;
    let backupWarning: string | undefined;
    let warnings: Json;
    if (accept && !interrupted?.isApplied) {
      const { oldText, newText } = await this.change(suggestionId);
      const { markdown } = await this.pages.readMarkdown(pageId);
      requireSingleMatch(markdown, oldText);
      const backup = await this.history.save(pageId, "수정 제안 수락");
      versionId = backup.version_id;
      backupWarning = backup.warning;
      const applying: Applying = { before: hash(markdown), after: hash(markdown.replace(oldText, () => newText)), version_id: versionId };
      await this.setStatus(suggestionId, "반영 중", member, JSON.stringify(applying));
      try {
        warnings = (await this.pages.editMarkdown(pageId, "update_content", { content_updates: [{ old_str: oldText, new_str: newText }] })).warnings;
      } catch (error) {
        // 4xx는 반영되지 않은 것이 확실하다. 그 밖에는 반영됐을 수 있어 "반영 중"으로 두고 다음에 확인한다
        if (error instanceof NotionError && error.status >= 400 && error.status < 500) await this.setStatus(suggestionId, "대기", "", "").catch(() => {});
        throw error;
      }
    }
    const status = accept ? "수락" : "거절";
    await this.setStatus(suggestionId, status, member).catch((error: Error) => {
      if (!accept) throw error;
      throw new Error(`본문에는 반영했지만 제안 상태를 저장하지 못했습니다. 같은 제안을 다시 수락하면 본문은 그대로 두고 상태만 마무리합니다. undo_version_id: ${versionId ?? "없음"}. ${error.message}`);
    });
    let commentWarning: string | undefined;
    if (row["토론 ID"])
      await this.client.post("/v1/comments", {
        discussion_id: row["토론 ID"], markdown: `${accept ? "✅" : "❌"} ${status}: ${escapeMarkdown(member)}`, markdown_version: "v2",
        display_name: { type: "custom", custom: { name: `${member} (Claude)` } },
      }).catch((error: Error) => { commentWarning = `처리는 끝났지만 댓글을 남기지 못했습니다. ${error.message}`; });
    return { status: `${status}했습니다.`, page_id: pageId, undo_version_id: versionId, warnings: [backupWarning, commentWarning, ...(warnings ?? [])].filter(Boolean) };
  }

  private setStatus = (suggestionId: string, status: string, member: string, applying?: string) =>
    this.pages.update(suggestionId, {
      properties: {
        상태: { select: { name: status } }, 처리자: { rich_text: richText(member) },
        ...(applying === undefined ? {} : { "반영 정보": { rich_text: richText(applying) } }),
      },
    });

  /** 반영하다 끊긴 제안이 본문에 들어갔는지 확인한다. */
  private async checkInterrupted(pageId: string, saved: string): Promise<{ isApplied: boolean; version_id?: string }> {
    const { before, after, version_id }: Applying = JSON.parse(saved);
    const current = hash((await this.pages.readMarkdown(pageId)).markdown);
    if (current !== before && current !== after)
      throw new Error(`이 제안은 반영하다 끊겼고 그 뒤 페이지가 바뀌어, 반영됐는지 알 수 없습니다. 페이지를 확인한 뒤 노션의 "MCP 수정 제안"에서 상태를 직접 "수락"이나 "대기"로 바꾸세요. 반영 전 버전: ${version_id ?? "없음"}`);
    return { isApplied: current === after, version_id };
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
