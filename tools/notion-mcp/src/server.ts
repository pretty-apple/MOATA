import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { TeamCalendar } from "./calendar.ts";
import { NotionClient, NotionError, type Json } from "./client.ts";
import type { Config } from "./config.ts";
import { contentTypeOf, fileBlock, uploadFile } from "./files.ts";
import {
  describePage, escapeMarkdown, parseCover, parseIcon, parseId, plainText, richText, summarizePage, titleOf, toProperties, toPropertySchema, toRestorable,
} from "./format.ts";
import { INSTRUCTIONS, MARKDOWN_GUIDE } from "./guide.ts";
import { History } from "./history.ts";
import { Hub } from "./hub.ts";
import { countMatches, detachReferences, Pages } from "./pages.ts";
import { Search } from "./search.ts";
import { Suggestions } from "./suggestions.ts";

const VIEW_TYPES = ["table", "board", "list", "calendar", "timeline", "gallery", "form", "chart", "map", "dashboard"] as const;
const READ = { readOnlyHint: true, openWorldHint: true };
const WRITE = { readOnlyHint: false, destructiveHint: false, openWorldHint: true };
const DESTRUCTIVE = { readOnlyHint: false, destructiveHint: true, openWorldHint: true };

const pageRef = z.string().describe("노션 페이지 주소 또는 ID");
const raw = z.record(z.string(), z.any());
const values = raw.describe('속성 이름과 값. 예: {"상태":"진행 중","마감":"2026-01-31","태그":["백엔드"]}. null이면 비운다. 노션 API 원본 형식도 된다.');
const icon = z.string().optional().describe('이모지, https 이미지 주소, "upload:파일ID", 없애려면 "none"');
const cover = z.string().optional().describe('https 이미지 주소, "upload:파일ID", 없애려면 "none"');
const position = z.object({ type: z.enum(["start", "end", "after_content", "before_content"]), anchor: z.string().optional() })
  .describe("after_content, before_content는 anchor에 기준 줄의 마크다운을 그대로 넣는다");

export function createServer(config: Config, wait?: (ms: number) => Promise<unknown>): McpServer {
  const client = new NotionClient(config, wait);
  const pages = new Pages(client);
  const hub = new Hub(client);
  const history = new History(client, pages, hub);
  const suggestions = new Suggestions(client, pages, hub, history);
  const calendar = new TeamCalendar(client, pages, hub);
  const search = new Search(client, pages, hub);
  const server = new McpServer({ name: "team-notion", version: "0.1.0" }, { instructions: INSTRUCTIONS });
  const signature = { type: "custom", custom: { name: `${config.memberName} (Claude)` } };

  function tool<Shape extends z.ZodRawShape>(
    name: string, description: string, annotations: Json, shape: Shape, run: (input: z.infer<z.ZodObject<Shape>>) => Promise<Json>,
  ) {
    const handler = async (input: Json) => {
      try {
        const result = await run(input);
        return { content: [{ type: "text" as const, text: typeof result === "string" ? result : JSON.stringify(result, null, 1) }] };
      } catch (error) {
        return { isError: true, content: [{ type: "text" as const, text: (error as Error).message }] };
      }
    };
    server.registerTool(name, { description, inputSchema: shape, annotations } as Json, handler as Json);
  }

  /** 여러 대상을 차례로 처리한다. 하나가 실패해도 이미 끝난 것과 실패한 것을 모두 알려준다. */
  async function forEachTarget<T>(targets: T[], run: (target: T) => Promise<Json>): Promise<Json> {
    const done: Json[] = [], failed: Json[] = [];
    for (const [index, target] of targets.entries()) {
      try { done.push(await run(target)); }
      catch (error) { failed.push({ index, target: typeof target === "string" ? target : undefined, error: (error as Error).message }); }
    }
    if (!done.length && failed.length) throw new Error(failed.map((each) => each.error).join("\n"));
    return { done, ...(failed.length ? { failed } : {}) };
  }

  const schemaOf = async (page: Json): Promise<Record<string, Json>> =>
    page.parent?.data_source_id ? (await client.get(`/v1/data_sources/${page.parent.data_source_id}`)).properties : { title: { type: "title" } };

  // ───────── 진단과 준비 ─────────
  tool("notion-check-access", "노션 연결과 권한을 진단하고 해결 방법을 알려준다. test_parent를 주면 그 아래에 시험 페이지를 만들어 쓰기, 수정, 댓글까지 확인하고 휴지통으로 옮긴다.",
    WRITE, { test_parent: pageRef.optional() }, async ({ test_parent }) => {
      const checks: Json[] = [];
      const check = async (name: string, run: () => Promise<Json>) => {
        try { const detail = await run(); checks.push({ name, ok: true, detail }); return true; }
        catch (error) { checks.push({ name, ok: false, problem: (error as Error).message }); return false; }
      };
      if (!(await check("토큰", async () => { const bot = await client.get("/v1/users/me"); return `${bot.bot?.workspace_name ?? "워크스페이스"} / 통합 ${bot.name}`; }))) return { ok: false, checks };
      let sample: Json;
      await check("연결된 페이지", async () => {
        const { results } = await client.post("/v1/search", { filter: { property: "object", value: "page" }, page_size: 10 });
        if (!results.length) throw new Error("통합에 연결된 페이지가 없습니다. 소유자가 팀 최상위 페이지의 ••• → 연결에서 통합을 추가해야 합니다. 방금 연결했다면 몇 분 뒤 다시 확인하세요.");
        sample = results[0];
        return results.map(titleOf);
      });
      if (sample) {
        await check("본문 읽기", async () => (await pages.readMarkdown(sample.id)).notes);
        await check("댓글 읽기", async () => `${(await client.get("/v1/comments", { block_id: sample.id })).results.length}개`);
      }
      await check("사용자 목록", async () => `${(await client.get("/v1/users", { page_size: 100 })).results.length}명 (게스트는 노션 API가 목록에 넣지 않음)`);
      await check("팀 작업 공간", async () => { await Promise.all([hub.need("history"), hub.need("suggestions"), hub.need("calendar")]); if (!(await hub.hasCalendarView())) throw new Error("팀 일정에 달력 보기가 없습니다. notion-setup-team-space를 다시 실행하면 보기만 만듭니다."); return "변경 기록, 수정 제안, 팀 일정 준비됨"; });
      if (test_parent) {
        let testPage: Json;
        await check("페이지 만들기 (Insert content)", async () => {
          testPage = await pages.create({ parent: { type: "page_id", page_id: parseId(test_parent) }, properties: { title: { title: richText("MCP 연결 시험 (자동 삭제)") } }, markdown: "시험 문장" });
          return testPage.url;
        });
        if (testPage) {
          await check("내용 고치기 (Update content)", async () => { await pages.editMarkdown(testPage.id, "update_content", { content_updates: [{ old_str: "시험 문장", new_str: "**고친 문장**" }] }); return "성공"; });
          await check("댓글 쓰기 (Insert comments)", async () => { await client.post("/v1/comments", { parent: { type: "page_id", page_id: testPage.id }, markdown: "시험 댓글", markdown_version: "v2", display_name: signature }); return "성공"; });
          await check("휴지통으로 옮기기", async () => { await pages.update(testPage.id, { in_trash: true }); return "성공"; });
        }
      }
      return { ok: checks.every((each) => each.ok), member: config.memberName, checks, ...(test_parent ? {} : { note: "쓰기 권한은 test_parent를 주어야 확인합니다." }) };
    });

  tool("notion-setup-team-space", "변경 기록, 수정 제안, 팀 일정을 저장할 데이터베이스를 팀 페이지 아래에 만든다. 팀에서 한 번만 실행한다. 이미 있으면 새로 만들지 않는다.",
    WRITE, { parent_page: pageRef }, ({ parent_page }) => hub.setup(parseId(parent_page)));

  // ───────── 검색과 조회 ─────────
  tool("notion-search", "통합에 연결된 노션 전체를 검색한다. scope가 title이면 제목만 빠르게, content면 본문까지 직접 읽어 찾는다(느림, 이어서 실행 가능). 기본값 all은 둘 다 한다.",
    READ, {
      query: z.string(), scope: z.enum(["all", "title", "content"]).default("all"),
      limit: z.number().int().min(1).max(100).default(20), max_pages: z.number().int().min(1).max(300).default(50).describe("이번에 새로 읽을 본문 수"),
      cursor: z.string().optional().describe("제목 검색 다음 쪽"), content_cursor: z.string().optional().describe("본문 검색 결과의 next_cursor"),
    }, async ({ query, scope, limit, max_pages, cursor, content_cursor }) => ({
      ...(scope !== "content" ? { titles: await search.titles(query, limit, cursor) } : {}),
      ...(scope !== "title" && query.trim() ? { contents: await search.contents(query, max_pages, content_cursor) } : {}),
    }));

  tool("notion-list-backlinks", "이 페이지를 링크하거나 언급한 페이지를 찾는다. 연결된 페이지의 본문을 읽어 찾으므로 느리다.",
    READ, { page: pageRef, max_pages: z.number().int().min(1).max(300).default(50), cursor: z.string().optional() }, ({ page, max_pages, cursor }) => search.backlinks(parseId(page), max_pages, cursor));

  tool("notion-fetch", '페이지(속성과 마크다운 본문), 데이터베이스, 데이터 소스(속성 구조, 템플릿, 보기)를 읽는다. "markdown-guide"를 넣으면 작성 문법을 돌려준다.',
    READ, { id: z.string().describe("노션 주소, ID 또는 markdown-guide"), include_comments: z.boolean().default(false) }, async ({ id, include_comments }) => {
      if (id === "markdown-guide") return MARKDOWN_GUIDE;
      const targetId = parseId(id);
      const missing = (error: unknown) => { if (error instanceof NotionError && [400, 404].includes(error.status)) return undefined; throw error; };
      const isDataSource = id.startsWith("collection://");
      const page = isDataSource ? undefined : await pages.retrieve(targetId).catch(missing);
      if (page) {
        const { markdown, isComplete, notes } = await pages.readMarkdown(targetId);
        const comments = include_comments ? (await client.collect((start_cursor) => client.get("/v1/comments", { block_id: targetId, start_cursor }))).items.map(describeComment) : undefined;
        return { type: "page", ...describePage(page), is_complete: isComplete, notes, comments, markdown };
      }
      const describeSource = async (source: Json) => {
        const [templates, views] = await Promise.all([
          client.get(`/v1/data_sources/${source.id}/templates`).then((each) => each.templates, () => []),
          client.get("/v1/views", { data_source_id: source.id, page_size: 100 }).then((each) => each.results.map((view: Json) => view.id), () => []),
        ]);
        return {
          data_source_id: source.id, title: titleOf(source), templates, view_ids: views,
          properties: Object.fromEntries(Object.entries(source.properties as Record<string, Json>).map(([name, property]) => {
            const { options, groups, ...rest } = property[property.type] ?? {};
            return [name, { type: property.type, ...(options ? { options: options.map((option: Json) => option.name) } : {}), ...(groups ? { groups: groups.map((group: Json) => group.name) } : {}), ...rest }];
          })),
        };
      };
      const database = isDataSource ? undefined : await client.get(`/v1/databases/${targetId}`).catch(missing);
      if (!database) return { type: "data_source", ...(await describeSource(await client.get(`/v1/data_sources/${targetId}`))) };
      return {
        type: "database", id: database.id, url: database.url, title: titleOf(database), description: plainText(database.description), parent: database.parent, is_inline: database.is_inline,
        data_sources: await Promise.all(database.data_sources.map(async (each: Json) => describeSource(await client.get(`/v1/data_sources/${each.id}`)))),
      };
    });

  tool("notion-get-file-url", "이미지나 파일 블록의 내려받기 주소를 얻는다. 주소는 잠시 뒤 만료된다.",
    READ, { block_id: z.string() }, async ({ block_id }) => {
      const block = await client.get(`/v1/blocks/${parseId(block_id)}`);
      const file = block[block.type];
      const url = file?.file?.url ?? file?.external?.url;
      if (!url) throw new Error(`파일 블록이 아닙니다. (종류: ${block.type})`);
      return { type: block.type, name: file.name, url, expires: file.file?.expiry_time };
    });

  // ───────── 페이지 ─────────
  tool("notion-create-pages", "페이지를 만들고 마크다운 문서를 통째로 넣는다. 제목, 토글, 콜아웃, 코드, 표를 쓸 수 있다. 데이터베이스에 넣으려면 parent에 데이터베이스나 데이터 소스를 준다.",
    WRITE, {
      parent: z.object({ page: pageRef.optional(), database: z.string().optional().describe("데이터베이스 또는 데이터 소스 주소나 ID") }),
      pages: z.array(z.object({
        title: z.string(), properties: values.optional(), content: z.string().optional().describe("마크다운 본문"), icon, cover,
        template_id: z.string().optional().describe("템플릿 ID. content와 함께 쓸 수 없다"),
      })).min(1).max(50),
      add_author: z.boolean().default(true).describe("본문 끝에 작성한 팀원 이름을 남긴다"),
    }, async ({ parent, pages: inputs, add_author }) => {
      if (Boolean(parent.page) === Boolean(parent.database)) throw new Error("parent에는 page와 database 중 하나만 넣으세요. 통합은 워크스페이스 최상위에 페이지를 만들 수 없어 상위 페이지가 꼭 필요합니다.");
      const source = parent.database ? await pages.dataSource(parent.database) : undefined;
      const schema = source?.properties ?? { title: { type: "title" } };
      const target = source ? { type: "data_source_id", data_source_id: source.id } : { type: "page_id", page_id: parseId(parent.page!) };
      return forEachTarget(inputs, async (input) => {
        if (input.template_id && input.content) throw new Error("template_id와 content는 함께 쓸 수 없습니다.");
        const author = add_author ? `<p color="gray">작성: ${escapeMarkdown(config.memberName)} (Claude)</p>` : "";
        const page = await pages.create({
          parent: target, properties: toProperties({ title: input.title, ...input.properties }, schema), icon: parseIcon(input.icon), cover: parseCover(input.cover),
          ...(input.template_id
            ? { template: { type: "template_id", template_id: parseId(input.template_id), timezone: "Asia/Seoul" } }
            : { markdown: [input.content, author].filter(Boolean).join("\n\n") }),
        });
        return { ...summarizePage(page), ...(input.template_id ? { note: "템플릿 내용은 잠시 뒤에 채워집니다." } : {}) };
      });
    });

  tool("notion-update-page", `페이지를 고친다. 고치기 전 내용은 자동으로 저장한다.
- update_properties: 제목("title")과 속성, 아이콘, 커버, 잠금
- update_content: 일부 찾아 바꾸기. new_str을 비우면 그 블록을 지운다
- insert_content: 원하는 위치에 추가
- move_content: 블록 순서 변경 (content에 옮길 부분을 그대로 넣고 position으로 위치 지정)
- replace_content: 본문 전체 교체
- apply_template: 템플릿 내용 추가`,
    DESTRUCTIVE, {
      page: pageRef, command: z.enum(["update_properties", "update_content", "insert_content", "move_content", "replace_content", "apply_template"]),
      properties: values.optional(), icon, cover, is_locked: z.boolean().optional(),
      content_updates: z.array(z.object({ old_str: z.string().min(1), new_str: z.string(), replace_all_matches: z.boolean().optional() })).max(100).optional(),
      content: z.string().optional().describe("insert_content, move_content, replace_content에 쓸 마크다운"), position: position.optional(), template_id: z.string().optional(),
      allow_deleting_content: z.boolean().default(false).describe("하위 페이지나 데이터베이스가 지워져도 되는지. 사용자 확인을 받은 뒤에만 true"),
    }, async (input) => {
      const pageId = parseId(input.page);
      const { command } = input;
      const need = <T>(value: T | undefined, name: string): T => { if (value === undefined) throw new Error(`${command}에는 ${name}이(가) 필요합니다.`); return value; };
      if (input.position && ["after_content", "before_content"].includes(input.position.type)) need(input.position.anchor, "position.anchor");
      const pageBody: Json = { icon: parseIcon(input.icon), cover: parseCover(input.cover), is_locked: input.is_locked };
      if (input.properties) pageBody.properties = toProperties(input.properties, await schemaOf(await pages.retrieve(pageId)));
      if (command === "apply_template") pageBody.template = { type: "template_id", template_id: parseId(need(input.template_id, "template_id")), timezone: "Asia/Seoul" };
      const hasPageBody = Object.values(pageBody).some((value) => value !== undefined);
      if (command === "update_properties" && !hasPageBody) throw new Error("바꿀 속성, 아이콘, 커버, 잠금 중 하나를 넣으세요.");

      let edit: [string, Json] | undefined;
      if (command === "update_content") edit = ["update_content", { content_updates: need(input.content_updates, "content_updates"), allow_deleting_content: input.allow_deleting_content }];
      if (command === "insert_content") edit = ["insert_content", { content: need(input.content, "content"), position: input.position ?? { type: "end" } }];
      if (command === "replace_content") edit = ["replace_content", { new_str: need(input.content, "content"), allow_deleting_content: input.allow_deleting_content }];
      const plan = async () => {
        const { markdown } = await pages.readMarkdown(pageId);
        const update = planMove(markdown, need(input.content, "content"), need(input.position, "position"));
        edit = ["update_content", { content_updates: [update], allow_deleting_content: false }];
        return { ...update, isAtEnd: markdown.trimEnd().endsWith(update.old_str) };
      };
      if (command === "move_content") await plan(); // 옮길 수 없으면 저장하기 전에 알린다
      const saved = await history.save(pageId, command);
      const move = command === "move_content" ? await plan() : undefined; // 저장하는 동안 바뀐 내용을 반영한다
      const result = edit ? await pages.editMarkdown(pageId, ...edit) : undefined;
      const isMixed = move?.isAtEnd && !result.markdown.trimEnd().endsWith(move.new_str.trimEnd());
      if (hasPageBody)
        await pages.update(pageId, pageBody).catch((error: Error) => {
          if (!edit) throw error;
          throw new Error(`본문은 이미 고쳤지만 속성, 아이콘, 커버, 잠금은 바꾸지 못했습니다. 본문 수정을 다시 실행하면 중복되니 update_properties만 다시 하세요. 고치기 전 version_id: ${saved.version_id ?? "없음"}. ${error.message}`);
        });
      return { status: "고쳤습니다.", page_id: pageId, version_id: saved.version_id, warning: saved.warning, warnings: result?.warnings,
        ...(isMixed ? { check_needed: "옮기는 순간 다른 사람이 페이지 끝을 고친 것 같습니다. 그 내용이 다른 줄에 붙었을 수 있으니 페이지를 다시 읽어 확인하세요." } : {}),
      };
    });

  tool("notion-move-pages", "페이지를 다른 페이지나 데이터베이스 아래로 옮긴다.",
    WRITE, { pages: z.array(pageRef).min(1).max(50), to_page: pageRef.optional(), to_database: z.string().optional() }, async ({ pages: targets, to_page, to_database }) => {
      if (Boolean(to_page) === Boolean(to_database)) throw new Error("to_page와 to_database 중 하나만 넣으세요.");
      const parent = to_database ? { type: "data_source_id", data_source_id: (await pages.dataSource(to_database)).id } : { type: "page_id", page_id: parseId(to_page!) };
      return forEachTarget(targets, async (target) => summarizePage(await client.post(`/v1/pages/${parseId(target)}/move`, { parent })));
    });

  tool("notion-duplicate-page", "페이지의 내용과 속성을 읽어 새 페이지로 복제한다. 하위 페이지는 복제하지 않고 링크로 넣는다.",
    WRITE, { page: pageRef, title: z.string().optional(), to_page: pageRef.optional().describe("비우면 원본과 같은 위치") }, async ({ page: input, title, to_page }) => {
      const pageId = parseId(input);
      const [page, content] = await Promise.all([pages.retrieve(pageId), pages.readMarkdown(pageId)]);
      const { markdown, notes } = detachReferences(content.markdown);
      const { values: copied, skipped } = toRestorable(page.properties);
      const newTitle = { title: richText(title ?? `${titleOf(page)} 복사본`) };
      const isSamePlace = !to_page && page.parent.type === "data_source_id";
      const parentPageId = to_page ? parseId(to_page) : page.parent.page_id;
      if (!isSamePlace && !parentPageId) throw new Error("원본이 최상위 페이지라 같은 위치에 만들 수 없습니다. to_page를 지정하세요.");
      const titleKey = Object.keys(page.properties).find((name) => page.properties[name].type === "title")!;
      // 업로드한 아이콘과 커버의 주소는 만료되므로 복사하지 않는다
      const reusable = (value: Json) => (["emoji", "external", "icon"].includes(value?.type) ? value : undefined);
      const copy = await pages.create({
        parent: isSamePlace ? { type: "data_source_id", data_source_id: page.parent.data_source_id } : { type: "page_id", page_id: parentPageId },
        properties: isSamePlace ? { ...copied, [titleKey]: newTitle } : { title: newTitle }, icon: reusable(page.icon), cover: reusable(page.cover), markdown,
      });
      return {
        ...summarizePage(copy),
        notes: [...notes, ...content.notes, ...(content.isComplete ? [] : ["읽지 못한 블록이 있어 복사본이 원본과 다를 수 있습니다."]), ...(isSamePlace && skipped.length ? [`복사하지 못한 속성: ${skipped.join(", ")}`] : [])],
      };
    });

  tool("notion-trash-pages", "페이지를 휴지통으로 옮긴다. notion-restore-pages로 복원할 수 있다. 사용자 확인을 받은 뒤 실행한다.",
    DESTRUCTIVE, { pages: z.array(pageRef).min(1).max(50) }, ({ pages: targets }) =>
      forEachTarget(targets, async (target) => summarizePage(await pages.update(parseId(target), { in_trash: true }))));

  tool("notion-restore-pages", "휴지통에 있는 페이지를 복원한다.",
    WRITE, { pages: z.array(pageRef).min(1).max(50) }, ({ pages: targets }) =>
      forEachTarget(targets, async (target) => summarizePage(await pages.update(parseId(target), { in_trash: false }))));

  // ───────── 파일 ─────────
  tool("notion-upload-file", "이 컴퓨터의 파일이나 웹 주소의 이미지·파일을 페이지에 넣는다. page를 비우면 올리기만 하고 file_upload_id를 돌려준다.",
    WRITE, {
      path: z.string().optional().describe("파일의 절대 경로"), url: z.url({ protocol: /^https$/ }).optional(), page: pageRef.optional(),
      caption: z.string().max(2000).optional(), after_block_id: z.string().optional().describe("이 블록 뒤에 넣는다. 비우면 맨 끝"),
    }, async ({ path, url, page, caption, after_block_id }) => {
      if (Boolean(path) === Boolean(url)) throw new Error("path와 url 중 하나만 넣으세요.");
      if (url && !page) throw new Error("url을 쓸 때는 page가 필요합니다.");
      const file = path ? await uploadFile(client, path) : undefined;
      if (!page) return { file_upload_id: file!.id, name: file!.name, note: '1시간 안에 아이콘·커버("upload:ID")나 파일 속성에 연결하세요.' };
      const block = fileBlock(file ? { id: file.id, contentType: file.contentType } : { url, contentType: contentTypeOf(url!) }, caption);
      const { results } = await client.patch(`/v1/blocks/${parseId(page)}/children`, {
        children: [block], ...(after_block_id ? { position: { type: "after_block", after_block: { id: parseId(after_block_id) } } } : {}),
      });
      return { status: "페이지에 넣었습니다.", block_id: results[0]?.id, file_upload_id: file?.id };
    });

  // ───────── 데이터베이스 ─────────
  const schemaInput = raw.describe('속성 이름과 종류. 예: {"이름":"title","상태":{"type":"select","options":["대기","완료"]},"마감":"date","담당":"people","금액":{"type":"number","format":"won"},"연결":{"type":"relation","data_source_id":"…"}}');
  const toSchema = (input: Record<string, Json>) => Object.fromEntries(Object.entries(input).map(([name, definition]) => [name, toPropertySchema(definition)]));

  tool("notion-create-database", "페이지 아래에 새 데이터베이스를 만든다. database를 주면 기존 데이터베이스에 데이터 소스를 추가한다.",
    WRITE, {
      parent_page: pageRef.optional(), database: z.string().optional(), title: z.string(), properties: schemaInput,
      description: z.string().optional(), is_inline: z.boolean().default(false), icon,
    }, async ({ parent_page, database, title, properties, description, is_inline, icon: iconInput }) => {
      if (Boolean(parent_page) === Boolean(database)) throw new Error("parent_page와 database 중 하나만 넣으세요.");
      const schema = toSchema(properties);
      if (!Object.values(schema).some((each) => each && "title" in each)) schema["이름"] = { title: {} };
      const parsedIcon = parseIcon(iconInput) ?? undefined;
      if (database) {
        const source = await client.post("/v1/data_sources", { parent: { type: "database_id", database_id: parseId(database) }, title: richText(title), properties: schema, icon: parsedIcon });
        return { data_source_id: source.id, title };
      }
      const created = await client.post("/v1/databases", {
        parent: { type: "page_id", page_id: parseId(parent_page!) }, title: richText(title), description: description ? richText(description) : undefined, is_inline, icon: parsedIcon,
        initial_data_source: { properties: schema },
      });
      return { id: created.id, url: created.url, title, data_sources: created.data_sources };
    });

  tool("notion-update-database", "데이터베이스의 제목, 설명, 아이콘, 위치, 잠금, 휴지통 상태를 바꾼다. 속성 구조는 notion-update-data-source로 바꾼다.",
    DESTRUCTIVE, {
      database: z.string(), title: z.string().optional(), description: z.string().optional(), icon, cover, is_inline: z.boolean().optional(), is_locked: z.boolean().optional(),
      to_page: pageRef.optional().describe("옮길 상위 페이지"), in_trash: z.boolean().optional().describe("true는 사용자 확인을 받은 뒤에만"),
    }, async (input) => {
      if (input.icon === "none" || input.cover === "none") throw new Error("데이터베이스의 아이콘과 커버는 노션 API로 없앨 수 없습니다. 노션에서 직접 지우거나 다른 것으로 바꾸세요.");
      const updated = await client.patch(`/v1/databases/${parseId(input.database)}`, {
        title: input.title === undefined ? undefined : richText(input.title), description: input.description === undefined ? undefined : richText(input.description),
        icon: parseIcon(input.icon), cover: parseCover(input.cover), is_inline: input.is_inline, is_locked: input.is_locked, in_trash: input.in_trash,
        parent: input.to_page ? { type: "page_id", page_id: parseId(input.to_page) } : undefined,
      });
      return { status: "바꿨습니다.", id: updated.id, url: updated.url, title: titleOf(updated) };
    });

  tool("notion-update-data-source", "데이터베이스의 속성을 추가, 변경, 이름 변경, 삭제한다. select 옵션은 전체 목록을 준다(빠진 옵션은 지워진다).",
    DESTRUCTIVE, {
      data_source: z.string().describe("데이터베이스 또는 데이터 소스 주소나 ID"), title: z.string().optional(), set_properties: schemaInput.optional(),
      rename_properties: z.record(z.string(), z.string()).optional().describe('{"이전 이름":"새 이름"}'),
      delete_properties: z.array(z.string()).optional().describe("모든 행에서 값이 사라지고 이 도구로는 되돌릴 수 없다. 사용자 확인을 받은 뒤에만"),
    }, async ({ data_source, title, set_properties, rename_properties, delete_properties }) => {
      const source = await pages.dataSource(data_source);
      const properties: Record<string, Json> = toSchema(set_properties ?? {});
      for (const name of [...Object.keys(rename_properties ?? {}), ...(delete_properties ?? [])]) {
        if (!source.properties[name]) throw new Error(`"${name}" 속성이 없습니다. 있는 속성: ${Object.keys(source.properties).join(", ")}`);
        if (name in properties) throw new Error(`"${name}" 속성에 두 가지 변경을 동시에 할 수 없습니다.`);
      }
      for (const [from, to] of Object.entries(rename_properties ?? {})) properties[from] = { name: to };
      for (const name of delete_properties ?? []) properties[name] = null;
      const updated = await client.patch(`/v1/data_sources/${source.id}`, { title: title === undefined ? undefined : richText(title), properties });
      return { status: "바꿨습니다.", data_source_id: updated.id, properties: Object.keys(updated.properties) };
    });

  tool("notion-query-data-source", "데이터베이스의 행을 필터와 정렬로 조회한다. filter와 sorts는 노션 API 형식이다.",
    READ, {
      data_source: z.string().describe("데이터베이스 또는 데이터 소스 주소나 ID"),
      filter: raw.optional().describe('예: {"property":"상태","select":{"equals":"완료"}} 또는 {"and":[…]}'),
      sorts: z.array(raw).optional().describe('예: [{"property":"마감","direction":"ascending"}]'),
      properties: z.array(z.string()).optional().describe("돌려받을 속성. 비우면 전부"), limit: z.number().int().min(1).max(100).default(50), cursor: z.string().optional(),
      archive_status: z.enum(["active", "archived", "all"]).optional(),
    }, async ({ data_source, filter, sorts, properties, limit, cursor, archive_status }) => {
      const source = await pages.dataSource(data_source);
      const response = await pages.query(source, { filter, sorts, page_size: limit, start_cursor: cursor, archive_status }, properties);
      return { rows: response.results.map((page: Json) => { const { id, url, properties: row } = describePage(page) as Json; return { id, url, properties: row }; }), next_cursor: response.has_more ? response.next_cursor : null };
    });

  tool("notion-manage-view", "데이터베이스 보기(표, 보드, 달력, 타임라인 등)를 만들고, 고치고, 지우고, 그 보기의 필터 그대로 행을 조회한다. filter, sorts, configuration은 노션 API 형식이다.",
    DESTRUCTIVE, {
      action: z.enum(["create", "get", "update", "delete", "query"]), view: z.string().optional().describe("보기 ID 또는 ?v=가 있는 주소. create 외에는 필수"),
      database: z.string().optional().describe("create에 필요"), name: z.string().optional(), type: z.enum(VIEW_TYPES).optional(),
      filter: raw.nullable().optional(), sorts: z.array(raw).nullable().optional(),
      configuration: raw.optional().describe('예: {"type":"calendar","date_property_id":"…"}, {"type":"board","group_by":{…}}'), limit: z.number().int().min(1).max(100).default(50),
    }, async (input) => {
      if (input.action === "create") {
        if (!input.database || !input.name || !input.type) throw new Error("create에는 database, name, type이 필요합니다.");
        const source = await pages.dataSource(input.database);
        return client.post("/v1/views", {
          database_id: source.parent.database_id, data_source_id: source.id, name: input.name, type: input.type,
          filter: input.filter ?? undefined, sorts: input.sorts ?? undefined, configuration: input.configuration,
        });
      }
      if (!input.view) throw new Error(`${input.action}에는 view가 필요합니다.`);
      const viewId = parseId(input.view, "view");
      if (input.action === "get") return client.get(`/v1/views/${viewId}`);
      if (input.action === "update") return client.patch(`/v1/views/${viewId}`, { name: input.name, filter: input.filter, sorts: input.sorts, configuration: input.configuration });
      if (input.action === "delete") { await client.delete(`/v1/views/${viewId}`); return { status: "보기를 지웠습니다. 데이터는 그대로입니다." }; }
      const query = await client.post(`/v1/views/${viewId}/queries`, { page_size: input.limit });
      const rows = await Promise.all(query.results.map(async ({ id }: Json) => { const { properties, url } = describePage(await pages.retrieve(id)) as Json; return { id, url, properties }; }));
      return { total: query.total_count, rows, has_more: query.has_more };
    });

  // ───────── 댓글과 사람 ─────────
  const describeComment = (comment: Json) => ({
    comment_id: comment.id, discussion_id: comment.discussion_id, on: comment.parent, by: comment.display_name?.resolved_name ?? comment.created_by?.id, time: comment.created_time, text: plainText(comment.rich_text),
  });

  tool("notion-get-comments", "페이지나 블록의 해결되지 않은 댓글을 읽는다. 본문 블록에 달린 댓글은 include_blocks를 켜야 나온다(블록마다 조회해 느림).",
    READ, { page: pageRef, include_blocks: z.boolean().default(false) }, async ({ page, include_blocks }) => {
      const pageId = parseId(page);
      const read = async (block_id: string) => (await client.collect((start_cursor) => client.get("/v1/comments", { block_id, start_cursor, page_size: 100 }))).items;
      const blocks = include_blocks ? await collectBlocks(client, pageId) : { items: [], isTruncated: false };
      const comments = (await Promise.all([pageId, ...blocks.items.map((block) => block.id)].map(read))).flat();
      return { comments: [...new Map(comments.map((comment) => [comment.id, describeComment(comment)])).values()], ...(blocks.isTruncated ? { note: "블록이 많아 앞부분만 확인했습니다." } : {}) };
    });

  tool("notion-create-comment", "페이지에 댓글을 달거나(page), 특정 문장이 있는 블록에 달거나(page와 block_text), 기존 댓글에 답글을 단다(discussion_id).",
    WRITE, { text: z.string().min(1).describe("굵게, 링크, 언급 등 인라인 마크다운"), page: pageRef.optional(), block_text: z.string().min(1).optional().describe("댓글을 달 블록에 있는 문장"), discussion_id: z.string().optional() },
    async ({ text, page, block_text, discussion_id }) => {
      if (Boolean(page) === Boolean(discussion_id)) throw new Error("page와 discussion_id 중 하나만 넣으세요.");
      let target: Json = { discussion_id };
      if (page) {
        const pageId = parseId(page);
        target = { parent: { type: "page_id", page_id: pageId } };
        if (block_text) {
          const { items, isTruncated } = await collectBlocks(client, pageId);
          const matches = items.filter((block) => plainText(block[block.type]?.rich_text).includes(block_text));
          if (matches.length !== 1) throw new Error(matches.length ? `그 문장이 있는 블록이 ${matches.length}개입니다. 더 길게 적어 하나만 가리키게 하세요.` : `그 문장이 있는 블록을 찾지 못했습니다.${isTruncated ? " 페이지가 길어 앞부분만 확인했습니다." : ""}`);
          target = { parent: { type: "block_id", block_id: matches[0].id } };
        }
      }
      return describeComment(await client.post("/v1/comments", { ...target, markdown: text, markdown_version: "v2", display_name: signature }));
    });

  tool("notion-edit-comment", "이 통합이 쓴 댓글을 고치거나 지운다. 다른 사람이 직접 쓴 댓글은 API로 바꿀 수 없다.",
    DESTRUCTIVE, { comment_id: z.string(), action: z.enum(["update", "delete"]), text: z.string().min(1).optional() }, async ({ comment_id, action, text }) => {
      const path = `/v1/comments/${parseId(comment_id)}`;
      if (action === "delete") { await client.delete(path); return { status: "댓글을 지웠습니다." }; }
      if (!text) throw new Error("update에는 text가 필요합니다.");
      return describeComment(await client.patch(path, { markdown: text, markdown_version: "v2" }));
    });

  tool("notion-mark-discussion-done", "토론에 해결됨 답글을 남긴다. 노션의 해결 버튼은 API로 누를 수 없어, 댓글을 숨기려면 노션에서 직접 눌러야 한다.",
    WRITE, { discussion_id: z.string() }, async ({ discussion_id }) => {
      await client.post("/v1/comments", { discussion_id, markdown: `✅ 해결됨: ${escapeMarkdown(config.memberName)}`, markdown_version: "v2", display_name: signature });
      return { status: "해결됨 답글을 남겼습니다. 댓글 자체는 열린 상태입니다." };
    });

  tool("notion-get-users", "워크스페이스 멤버를 조회한다. 게스트는 목록에 나오지 않지만 user_id를 알면 조회된다.",
    READ, { user_id: z.string().optional() }, async ({ user_id }) => {
      if (user_id) return client.get(`/v1/users/${parseId(user_id)}`);
      return (await client.collect((start_cursor) => client.get("/v1/users", { start_cursor, page_size: 100 }))).items.map(({ id, name, type }) => ({ id, name, type }));
    });

  tool("notion-query-meeting-notes", "AI 회의록을 최근 순으로 조회한다. 요금제에서 AI 회의록을 쓸 수 있어야 한다.",
    READ, { limit: z.number().int().min(1).max(50).default(20) }, ({ limit }) =>
      client.post("/v1/blocks/meeting_notes/query", { sort: [{ property: "created_time", direction: "descending" }], limit }));

  // ───────── 버전 기록 ─────────
  tool("notion-list-versions", "이 MCP가 페이지를 고치기 전에 저장한 버전 목록을 본다. 노션에서 직접 고친 내역은 그 뒤 MCP로 고치거나 notion-save-version을 할 때 저장된다.",
    READ, { page: pageRef, limit: z.number().int().min(1).max(100).default(20) }, ({ page, limit }) => history.list(parseId(page), limit));
  tool("notion-save-version", "페이지의 현재 내용을 버전으로 저장한다.", WRITE, { page: pageRef, note: z.string().max(200).default("직접 저장") }, async ({ page, note }) => {
    const saved = await history.save(parseId(page), note);
    if (!saved.version_id) throw new Error(saved.warning);
    return saved;
  });
  tool("notion-view-version", "저장된 버전의 내용을 읽는다.", READ, { version_id: z.string() }, ({ version_id }) => history.read(parseId(version_id)));
  tool("notion-compare-versions", "저장된 버전을 현재 페이지나 다른 버전과 비교해 바뀐 줄을 보여준다.",
    READ, { version_id: z.string(), other_version_id: z.string().optional() }, ({ version_id, other_version_id }) => history.compare(parseId(version_id), other_version_id && parseId(other_version_id)));
  tool("notion-restore-version", "페이지를 저장된 버전으로 되돌린다. 먼저 notion-compare-versions로 차이를 보여주고 사용자 확인을 받는다. 되돌리기 전 내용도 저장한다.",
    DESTRUCTIVE, { version_id: z.string(), allow_deleting_content: z.boolean().default(false) }, ({ version_id, allow_deleting_content }) => history.restore(parseId(version_id), allow_deleting_content));

  // ───────── 수정 제안 ─────────
  tool("notion-create-suggested-edit", "본문을 바로 고치지 않고 수정 제안을 남긴다. 페이지에 댓글로 알린다.",
    WRITE, { page: pageRef, old_str: z.string().min(1).describe("바꿀 부분. notion-fetch의 markdown에서 그대로 복사"), new_str: z.string(), reason: z.string().max(1000).default("") },
    ({ page, old_str, new_str, reason }) => suggestions.create(parseId(page), old_str, new_str, reason));
  tool("notion-list-suggested-edits", "수정 제안을 조회한다.", READ, { page: pageRef.optional(), status: z.enum(["대기", "수락", "거절", "전체"]).default("대기"), cursor: z.string().optional().describe("이전 결과의 next_cursor") },
    ({ page, status, cursor }) => suggestions.list(page && parseId(page), status, cursor));
  tool("notion-resolve-suggested-edit", "수정 제안을 수락해 본문에 반영하거나 거절한다. 사용자가 정한 대로만 실행한다.",
    DESTRUCTIVE, { suggestion_id: z.string(), decision: z.enum(["accept", "reject"]) }, ({ suggestion_id, decision }) => suggestions.resolve(parseId(suggestion_id), decision === "accept"));

  // ───────── 팀 일정 ─────────
  const day = z.string().regex(/^\d{4}-\d{2}-\d{2}/, "2026-01-31 또는 2026-01-31T10:00 형식");
  const eventFields = { end: day.optional(), attendees: z.array(z.string()).optional().describe("참석자 이름"), location: z.string().optional(), memo: z.string().optional() };
  const when = "날짜만 쓰면 종일, 2026-01-31T10:00처럼 쓰면 한국 시간";
  tool("notion-calendar-list-events", "팀 일정을 기간으로 조회한다. 개인 노션 캘린더나 구글 캘린더가 아니라 팀 노션의 일정 데이터베이스다.",
    READ, { from: day, to: day, include_cancelled: z.boolean().default(false) }, ({ from, to, include_cancelled }) => calendar.list(from, to, include_cancelled));
  tool("notion-calendar-create-event", `팀 일정을 등록한다. ${when}. 초대 메일은 보내지 않는다.`, WRITE, { title: z.string().min(1), start: day, ...eventFields }, (input) => calendar.create(input));
  tool("notion-calendar-update-event", `팀 일정을 고친다. ${when}.`, WRITE, { event_id: z.string(), title: z.string().optional(), start: day.optional(), ...eventFields },
    ({ event_id, ...input }) => calendar.update(parseId(event_id), input));
  tool("notion-calendar-cancel-event", "팀 일정을 취소로 표시한다.", DESTRUCTIVE, { event_id: z.string() }, ({ event_id }) => calendar.cancel(parseId(event_id)));

  return server;
}

/** 옮길 부분부터 기준 위치까지를 한 번에 바꾼다. 그 사이 누가 고쳤으면 전체가 실패해, 지워지기만 하는 일이 없다.
 * 앞뒤 이웃 줄도 함께 찾아, 양 끝 줄에 글자가 덧붙은 경우도 실패하게 한다. */
export function planMove(markdown: string, content: string, target: { type: string; anchor?: string }): { old_str: string; new_str: string } {
  const part = content.trim();
  if (countMatches(markdown, part) !== 1) throw new Error("옮길 부분이 페이지에 정확히 한 번 있어야 합니다. notion-fetch의 markdown에서 그대로 복사하세요.");
  if (/<(page|database|folder)\b/.test(part)) throw new Error("하위 페이지나 데이터베이스가 있는 부분은 지워질 위험이 있어 옮기지 않습니다. 노션에서 직접 끌어 옮기세요.");
  const partAt = markdown.indexOf(part), partEnd = partAt + part.length;
  const lines = `${markdown.slice(0, partAt)}\n${markdown.slice(partEnd)}`.split("\n").filter((line) => line.trim());
  const anchor = target.type === "start" ? lines[0] : target.type === "end" ? lines.at(-1) : target.anchor?.trim();
  const anchorAt = anchor ? markdown.indexOf(anchor) : -1;
  if (!anchor || countMatches(markdown, anchor) !== 1 || (anchorAt < partEnd && partAt < anchorAt + anchor.length))
    throw new Error("기준 위치가 한 곳으로 정해지지 않습니다. after_content나 before_content로 한 번만 나오는 문장을 anchor에 넣으세요.");
  const moved = target.type === "end" || target.type === "after_content" ? `${anchor}\n\n${part}` : `${part}\n\n${anchor}`;
  const start = Math.min(partAt, anchorAt), end = Math.max(partEnd, anchorAt + anchor.length);
  const between = partAt < anchorAt
    ? markdown.slice(partEnd, anchorAt).replace(/^\n+/, "") + moved
    : moved + markdown.slice(anchorAt + anchor.length, partAt).replace(/\n+$/, "");
  const before = markdown.slice(0, start).match(/[^\n]+\n+$/)?.[0] ?? "", after = markdown.slice(end).match(/^\n+[^\n]+/)?.[0] ?? "";
  return { old_str: before + markdown.slice(start, end) + after, new_str: before + between + after };
}

async function collectBlocks(client: NotionClient, rootId: string, limit = 300): Promise<{ items: Json[]; isTruncated: boolean }> {
  const items: Json[] = [];
  const queue = [rootId];
  while (queue.length && items.length < limit) {
    const parentId = queue.shift()!;
    const children = await client.collect((start_cursor) => client.get(`/v1/blocks/${parentId}/children`, { start_cursor, page_size: 100 }), limit);
    for (const block of children.items) {
      items.push(block);
      if (block.has_children && !["child_page", "child_database"].includes(block.type)) queue.push(block.id);
    }
    if (children.hasMore) return { items: items.slice(0, limit), isTruncated: true };
  }
  return { items: items.slice(0, limit), isTruncated: queue.length > 0 || items.length > limit };
}
