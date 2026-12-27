import { createHash } from "node:crypto";
import type { Json, NotionClient } from "./client.ts";
import { chunkText, richText, titleOf, toRestorable } from "./format.ts";
import { codeBlock, NOT_SET_UP, readCodeBlocks, readRow, type Hub } from "./hub.ts";
import type { Pages } from "./pages.ts";

const CHUNKS_PER_BLOCK = 50; // 코드 블록 하나에 10만 자. 요청당 500KB 제한을 넘지 않는다
type Saved = { version_id?: string; restorable: boolean; warning?: string };
type Snapshot = { pageId: string; title: string; markdown: string; isComplete: boolean; properties: Record<string, Json>; skipped: string[]; sha256: string };

const hash = (text: string) => createHash("sha256").update(text).digest("hex");

/** 공개 API에 버전 기록이 없어, 이 MCP가 고치기 직전의 내용을 노션에 따로 저장한다. */
export class History {
  constructor(private readonly client: NotionClient, private readonly pages: Pages, private readonly hub: Hub) {}

  /** 저장한 버전 ID를 돌려준다. 저장하지 못하면 이유를 warning으로 알린다. */
  async save(pageId: string, action: string): Promise<Saved & { skipped?: string[] }> {
    const dataSource = await this.hub.find("history");
    if (!dataSource) return { restorable: false, warning: `이전 내용을 저장하지 못했습니다. ${NOT_SET_UP}` };
    const [page, content] = await Promise.all([this.pages.retrieve(pageId), this.pages.readMarkdown(pageId)]);
    const { values, skipped } = toRestorable(page.properties);
    const meta = { pageId, title: titleOf(page), isComplete: content.isComplete, properties: values, skipped, sha256: hash(content.markdown) };

    const chunks = chunkText(content.markdown);
    const blocks: Json[] = [];
    for (let start = 0; start < chunks.length; start += CHUNKS_PER_BLOCK) blocks.push(codeBlock(chunks.slice(start, start + CHUNKS_PER_BLOCK), "markdown"));
    const metaChunks = chunkText(JSON.stringify(meta));
    for (let start = 0; start < metaChunks.length; start += CHUNKS_PER_BLOCK) blocks.push(codeBlock(metaChunks.slice(start, start + CHUNKS_PER_BLOCK), "json"));

    const version = await this.pages.create({
      parent: { type: "data_source_id", data_source_id: dataSource.id },
      properties: {
        제목: { title: richText(meta.title) }, "페이지 ID": { rich_text: richText(pageId) }, 페이지: { url: page.url },
        작업: { rich_text: richText(action) }, 작성자: { rich_text: richText(this.client.config.memberName) },
      },
      children: blocks.slice(0, 1),
    });
    for (const block of blocks.slice(1)) await this.client.patch(`/v1/blocks/${version.id}/children`, { children: [block] });
    return { version_id: version.id, restorable: content.isComplete, ...(skipped.length ? { skipped } : {}), ...(content.isComplete ? {} : { warning: "페이지에 읽지 못한 블록이 있어 이 버전은 비교만 되고 되돌릴 수 없습니다." }) };
  }

  async list(pageId: string, limit: number): Promise<Json[]> {
    const dataSource = await this.hub.need("history");
    const { results } = await this.pages.query(dataSource, {
      filter: { property: "페이지 ID", rich_text: { equals: pageId } },
      sorts: [{ timestamp: "created_time", direction: "descending" }], page_size: limit,
    });
    return results.map((page: Json) => {
      const row = readRow(page);
      return { version_id: page.id, title: row["제목"], saved_before: row["작업"], member: row["작성자"], time: page.created_time };
    });
  }

  async read(versionId: string): Promise<Snapshot> {
    const blocks = await readCodeBlocks(this.client, versionId);
    const join = (language: string) => blocks.filter((block) => block.language === language).map((block) => block.text).join("");
    const json = join("json");
    if (!json) throw new Error("변경 기록 페이지가 아니거나 저장이 중간에 끊긴 버전입니다.");
    return { ...JSON.parse(json), markdown: join("markdown") };
  }

  async compare(versionId: string, otherVersionId?: string): Promise<Json> {
    const before = await this.read(versionId);
    const after = otherVersionId ? await this.read(otherVersionId) : await this.pages.readMarkdown(before.pageId);
    return { title: before.title, compared_with: otherVersionId ?? "현재 페이지", diff: diffLines(before.markdown, after.markdown) };
  }

  async restore(versionId: string, allowDeletingContent: boolean): Promise<Json> {
    const version = await this.read(versionId);
    if (!version.isComplete) throw new Error("이 버전은 일부 블록이 빠진 채 저장되어, 되돌리면 내용이 사라집니다. 비교해서 필요한 부분만 고치세요.");
    if (hash(version.markdown) !== version.sha256) throw new Error("저장된 버전이 원본과 다릅니다. 기록 페이지가 수정된 것 같아 되돌리지 않았습니다.");
    const backup = await this.save(version.pageId, "되돌리기");
    if (!backup.restorable) throw new Error(`지금 내용을 완전히 저장할 수 없어 되돌리지 않았습니다. 되돌리면 지금 내용을 되찾을 수 없습니다. ${backup.warning}`);
    const result = await this.pages.editMarkdown(version.pageId, "replace_content", { new_str: version.markdown, allow_deleting_content: allowDeletingContent });
    // 지금 값을 저장하지 못한 속성(파일 등)은 덮어쓰면 되찾을 수 없으니 그대로 둔다
    const kept = [...new Set([...version.skipped, ...(backup.skipped ?? [])])];
    const properties = Object.fromEntries(Object.entries(version.properties).filter(([name]) => !kept.includes(name)));
    if (Object.keys(properties).length)
      await this.pages.update(version.pageId, { properties }).catch((error: Error) => {
        throw new Error(`본문은 되돌렸지만 속성은 되돌리지 못했습니다. 되돌리기 전 내용은 undo_version_id ${backup.version_id}에 있습니다. ${error.message}`);
      });
    return {
      status: "되돌렸습니다.", page_id: version.pageId, undo_version_id: backup.version_id, warnings: result.warnings,
      ...(kept.length ? { not_restored_properties: kept } : {}),
    };
  }
}

/** 바뀐 줄을 -, +로 표시한다. 앞뒤 같은 줄은 3줄만 남긴다. */
export function diffLines(before: string, after: string): string {
  if (before === after) return "(차이 없음)";
  const a = before.split("\n"), b = after.split("\n");
  let head = 0;
  while (head < a.length && head < b.length && a[head] === b[head]) head++;
  let tail = 0;
  while (tail < a.length - head && tail < b.length - head && a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail++;
  const left = a.slice(head, a.length - tail), right = b.slice(head, b.length - tail);
  const body: string[] = [];
  if (left.length * right.length > 4_000_000) body.push(...left.map((line) => `- ${line}`), ...right.map((line) => `+ ${line}`));
  else {
    const width = right.length + 1;
    const lengths = new Uint32Array((left.length + 1) * width);
    for (let i = left.length - 1; i >= 0; i--)
      for (let j = right.length - 1; j >= 0; j--)
        lengths[i * width + j] = left[i] === right[j] ? lengths[(i + 1) * width + j + 1] + 1 : Math.max(lengths[(i + 1) * width + j], lengths[i * width + j + 1]);
    for (let i = 0, j = 0; i < left.length || j < right.length; ) {
      if (i < left.length && j < right.length && left[i] === right[j]) { body.push(`  ${left[i]}`); i++; j++; }
      else if (j >= right.length || (i < left.length && lengths[(i + 1) * width + j] >= lengths[i * width + j + 1])) body.push(`- ${left[i++]}`);
      else body.push(`+ ${right[j++]}`);
    }
  }
  return [...a.slice(Math.max(0, head - 3), head).map((line) => `  ${line}`), ...body, ...a.slice(a.length - tail, a.length - tail + 3).map((line) => `  ${line}`)].join("\n");
}
