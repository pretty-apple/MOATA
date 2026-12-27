import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, beforeEach, afterEach, describe, test } from "node:test";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import { fillDates } from "../src/calendar.ts";
import { loadConfig, resolveBaseUrl } from "../src/config.ts";
import { isSensitivePath } from "../src/files.ts";
import { chunkText, parseId, toRestorable } from "../src/format.ts";
import { diffLines } from "../src/history.ts";
import { detachReferences } from "../src/pages.ts";
import { createServer, planMove } from "../src/server.ts";
import { FakeNotion } from "./fake-notion.ts";

type Json = any;
let notion: FakeNotion, client: Client, home: Json;
const waits: number[] = [];
const usedTools = new Set<string>();
let toolNames: string[] = [];

async function connect(token = "test-token") {
  const server = createServer({ token, memberName: "윤_종휘", hubPageId: "", baseUrl: notion.baseUrl }, async (ms) => void waits.push(ms));
  const connected = new Client({ name: "test", version: "0" });
  const [a, b] = InMemoryTransport.createLinkedPair();
  await Promise.all([server.connect(a), connected.connect(b)]);
  return connected;
}
async function call(name: string, input: Json = {}, from = client): Promise<Json> {
  usedTools.add(name);
  const result: Json = await from.callTool({ name, arguments: input }, undefined, { timeout: 10_000 });
  if (result.isError) throw new Error(result.content[0].text);
  try { return JSON.parse(result.content[0].text); } catch { return result.content[0].text; }
}
const setUp = () => call("notion-setup-team-space", { parent_page: home.url });

beforeEach(async () => {
  waits.length = 0;
  notion = await new FakeNotion().start();
  home = notion.addPage("모아타", "홈");
  client = await connect();
  toolNames = (await client.listTools()).tools.map((each) => each.name);
});
afterEach(async () => {
  await client.close();
  notion.stop();
  assert.deepEqual(notion.schemaErrors, [], "노션 공식 명세와 맞지 않는 요청");
});
after(() => assert.deepEqual(toolNames.filter((name) => !usedTools.has(name)), [], "시험하지 않은 도구"));

describe("페이지", () => {
  test("마크다운 문서를 통째로 넣어 만들고 작성자를 남긴다", async () => {
    const content = '# 제목\n\n## 소제목\n\n<callout icon="💡">\n본문\n</callout>\n\n<toggle>\n접기\n\n내용\n</toggle>\n\n```ts\nconst a = 1;\n```\n\n**굵게** <span color="red">빨강</span> [링크](https://example.com)';
    const { done } = await call("notion-create-pages", { parent: { page: home.url }, pages: [{ title: "새 글", content, icon: "📄", cover: "https://example.com/a.png" }] });
    assert.equal(done[0].title, "새 글");
    assert.ok(notion.markdown.get(done[0].id)!.startsWith(content));
    assert.match(notion.markdown.get(done[0].id)!, /작성: 윤\\_종휘 \(Claude\)/);
  });
  test("일부 실패해도 만든 것과 실패한 것을 함께 알려준다", async () => {
    notion.failures.push({ status: 400, code: "validation_error", when: (each) => each.body?.markdown?.startsWith("둘") });
    const result = await call("notion-create-pages", { parent: { page: home.id }, pages: [{ title: "1", content: "하나" }, { title: "2", content: "둘" }] });
    assert.equal(result.done.length, 1);
    assert.equal(result.failed[0].index, 1);
  });
  test("제목 변경, 부분 수정, 삽입, 전체 교체", async () => {
    const page = notion.addPage("이전", "가\n나\n다", { type: "page_id", page_id: home.id });
    await call("notion-update-page", { page: page.id, command: "update_properties", properties: { title: "이후" }, icon: "none", is_locked: false });
    assert.equal(page.properties.title.title[0].plain_text, "이후");
    await call("notion-update-page", { page: page.id, command: "update_content", content_updates: [{ old_str: "나", new_str: "$& 나2" }] });
    assert.equal(notion.markdown.get(page.id), "가\n$& 나2\n다");
    await call("notion-update-page", { page: page.id, command: "insert_content", content: "라", position: { type: "after_content", anchor: "가" } });
    assert.equal(notion.markdown.get(page.id), "가\n라\n$& 나2\n다");
    await call("notion-update-page", { page: page.id, command: "replace_content", content: "전부 새로" });
    assert.equal(notion.markdown.get(page.id), "전부 새로");
    await call("notion-update-page", { page: page.id, command: "apply_template", template_id: home.id });
  });
  test("블록 순서를 바꾼다", async () => {
    const page = notion.addPage("순서", "# A\n\n# B\n\n# C");
    await call("notion-update-page", { page: page.id, command: "move_content", content: "# A", position: { type: "end" } });
    assert.deepEqual(notion.markdown.get(page.id)!.split("\n").filter(Boolean), ["# B", "# C", "# A"]);
    assert.throws(() => planMove('x\n<page url="u">하위</page>\ny', '<page url="u">하위</page>', { type: "end" }), /하위 페이지/);
    assert.throws(() => planMove("a\nb\na", "a", { type: "end" }), /한 번/);
  });
  test("옮기는 사이 다른 사람이 고치면 아무것도 지우지 않는다", async () => {
    const page = notion.addPage("순서", "# A\n\n# B\n\n# C");
    for (const [content, position, expected] of [
      ["# C", { type: "start" }, "# C\n\n# A\n\n# B"], ["# C", { type: "after_content", anchor: "# A" }, "# A\n\n# C\n\n# B"], ["# A", { type: "before_content", anchor: "# C" }, "# B\n\n# A\n\n# C"],
    ] as const) {
      const { old_str, new_str } = planMove(notion.markdown.get(page.id)!, content, position);
      assert.equal(notion.markdown.get(page.id)!.replace(old_str, new_str), expected);
    }
    // 기준 줄 끝에 글자가 덧붙어도, 앞에 글자가 붙어도 일치하지 않는다
    const down = planMove("# Z\n\n# A\n\n# B\n\n# C", "# A", { type: "after_content", anchor: "# B" });
    for (const edited of ["# Z\n\n# A\n\n# B 고침\n\n# C", "# Z\n\n고침 # A\n\n# B\n\n# C"]) {
      notion.markdown.set(page.id, edited);
      await assert.rejects(call("notion-update-page", { page: page.id, command: "update_content", content_updates: [down] }));
      assert.equal(notion.markdown.get(page.id), edited);
    }
  });
  test("옮기는 순간 페이지 끝이 바뀌면 확인하라고 알린다", async () => {
    const page = notion.addPage("순서", "# A\n\n# B");
    const move = () => call("notion-update-page", { page: page.id, command: "move_content", content: "# A", position: { type: "end" } });
    notion.beforeEdit = () => notion.markdown.set(page.id, "# A\n\n# B 고침");
    assert.match((await move()).check_needed, /다시 읽어/);
    notion.beforeEdit = undefined;
    notion.markdown.set(page.id, "# A\n\n# B");
    assert.equal((await move()).check_needed, undefined);
  });
  test("본문만 고쳐지고 속성이 실패하면 그 사실과 되돌릴 버전을 알려준다", async () => {
    await setUp();
    const page = notion.addPage("글", "가");
    notion.failures.push({ status: 400, code: "validation_error", when: (each) => each.method === "PATCH" && Boolean(each.body?.icon) });
    await assert.rejects(call("notion-update-page", { page: page.id, command: "insert_content", content: "나", icon: "📄" }), /본문은 이미 고쳤지만.*version_id: [0-9a-f]/);
    assert.equal(notion.markdown.get(page.id), "가\n나");
  });
  test("하위 페이지가 지워지는 수정은 막는다", async () => {
    const page = notion.addPage("부모", '<page url="https://app.notion.com/p/x">자식</page>');
    await assert.rejects(call("notion-update-page", { page: page.id, command: "replace_content", content: "덮어쓰기" }), /delete child pages/);
    assert.match(notion.markdown.get(page.id)!, /자식/);
  });
  test("이동, 복제, 휴지통, 복원", async () => {
    const page = notion.addPage("원본", '글\n<page url="https://app.notion.com/p/x">자식</page>', { type: "page_id", page_id: home.id });
    const target = notion.addPage("대상");
    await call("notion-move-pages", { pages: [page.id], to_page: target.id });
    assert.equal(page.parent.page_id, target.id);
    const copy = await call("notion-duplicate-page", { page: page.id });
    assert.equal(copy.title, "원본 복사본");
    assert.match(notion.markdown.get(copy.id)!, /<mention url="https:\/\/app\.notion\.com\/p\/x">자식<\/mention>/);
    await call("notion-trash-pages", { pages: [page.id] });
    assert.equal(page.in_trash, true);
    await call("notion-restore-pages", { pages: [page.id] });
    assert.equal(page.in_trash, false);
  });
  test("복제할 때 동기화 블록의 원본 주소를 뗀다", () => {
    assert.equal(detachReferences('<synced-block url="u">\n글\n</synced-block>').markdown, "<synced-block>\n글\n</synced-block>");
  });
});

describe("데이터베이스", () => {
  test("만들고, 속성을 바꾸고, 행을 넣고 조회한다", async () => {
    const { id } = await call("notion-create-database", { parent_page: home.id, title: "할 일", properties: { 이름: "title", 상태: { type: "select", options: ["대기", "완료"] }, 마감: "date", 금액: { type: "number", format: "won" } } });
    await call("notion-update-data-source", { data_source: id, set_properties: { 태그: { type: "multi_select", options: ["백엔드"] } }, rename_properties: { 금액: "비용" }, delete_properties: ["마감"] });
    const { done } = await call("notion-create-pages", { parent: { database: id }, add_author: false, pages: [{ title: "로그인", properties: { 상태: "완료", 비용: "1000", 태그: ["백엔드"] } }] });
    const { rows } = await call("notion-query-data-source", { data_source: id, filter: { property: "상태", select: { equals: "완료" } }, sorts: [{ property: "이름", direction: "ascending" }] });
    assert.deepEqual(rows[0], { id: done[0].id, url: done[0].url, properties: { 이름: "로그인", 상태: "완료", 비용: 1000, 태그: ["백엔드"] } });
    assert.equal((await call("notion-fetch", { id })).data_sources[0].properties["상태"].options.length, 2);
    await call("notion-update-database", { database: id, title: "새 이름", icon: "✅" });
    await assert.rejects(call("notion-update-database", { database: id, icon: "none" }), /없앨 수 없습니다/);
    await call("notion-update-data-source", { data_source: id, set_properties: { id: "number" } });
    const { done: [numbered] } = await call("notion-create-pages", { parent: { database: id }, pages: [{ title: "번호", properties: { id: 42 } }] });
    const row = (await call("notion-query-data-source", { data_source: id })).rows.find((each: Json) => each.id === numbered.id);
    assert.equal(row.properties.id, 42);
    await assert.rejects(call("notion-create-pages", { parent: { database: id }, pages: [{ title: "x", properties: { 없음: 1 } }] }), /"없음" 속성이 없습니다.*이름/);
    await assert.rejects(call("notion-create-pages", { parent: { database: id }, pages: [{ title: "x", properties: { 비용: "많음" } }] }), /숫자가 아닙니다/);
    const view = await call("notion-manage-view", { action: "create", database: id, name: "표", type: "table" });
    await call("notion-manage-view", { action: "update", view: view.id, name: "새 표", filter: null });
    for (const action of ["get", "query", "delete"]) await call("notion-manage-view", { action, view: view.id });
  });
});

describe("검색과 읽기", () => {
  test("제목에 없는 낱말도 본문에서 찾고, 이어서 읽는다", async () => {
    notion.addPage("회의", "배차 정책을 정했다");
    notion.addPage("메모", "점심");
    const first = await call("notion-search", { query: "배차 정책" });
    assert.equal(first.titles.results.length, 0);
    assert.equal(first.contents.results[0].title, "회의");
    const partial = await call("notion-search", { query: "없는말", scope: "content", max_pages: 1 }, await connect());
    assert.match(partial.contents.note, /2개/);
  });
  test("읽지 못한 페이지가 뒤 페이지 검색을 막지 않는다", async () => {
    notion.addPage("뒤", "찾는말");
    const isBroken = (each: Json) => each.path === `/v1/pages/${home.id}/markdown`;
    const input = { query: "찾는말", scope: "content", max_pages: 1 };
    notion.failures.push({ status: 400, code: "validation_error", when: isBroken }, { status: 400, code: "validation_error", when: isBroken });
    assert.equal((await call("notion-search", input)).contents.results.length, 0);
    const second = (await call("notion-search", input)).contents;
    assert.deepEqual([second.results[0].title, second.unreadable_pages], ["뒤", 1]);
  });
  test("일부만 읽은 페이지를 알리고, 2,000개 뒤도 이어서 찾는다", async () => {
    notion.unknownBlocks = ["22222222-2222-4222-8222-222222222222"];
    const partial = (await call("notion-search", { query: "없는말", scope: "content" })).contents;
    assert.equal(partial.incomplete_pages[0].id, home.id);
    assert.deepEqual((await call("notion-search", { query: "없는말", scope: "content" })).contents.incomplete_pages, partial.incomplete_pages);
    notion.unknownBlocks = [];
    notion.searchPageSize = 100;
    for (let count = 0; count < 1999; count++) notion.addPage("채움", "");
    notion.addPage("마지막", "찾는말");
    let contents: Json;
    for (let run = 0; run < 7; run++) contents = (await call("notion-search", { query: "찾는말", scope: "content", max_pages: 300 })).contents;
    assert.equal(contents.results.length, 0);
    contents = (await call("notion-search", { query: "찾는말", scope: "content", content_cursor: contents.next_cursor })).contents;
    assert.equal(contents.results[0].title, "마지막");
  });
  test("역링크, 사용자, 회의록, 작성 문법", async () => {
    notion.addPage("링크", `[홈](${home.url})`);
    assert.deepEqual((await call("notion-list-backlinks", { page: home.id })).results.map((each: Json) => each.title), ["링크"]);
    assert.equal((await call("notion-get-users"))[0].name, "소유자");
    await call("notion-query-meeting-notes");
    assert.match(await call("notion-fetch", { id: "markdown-guide" }), /콜아웃/);
    assert.equal((await call("notion-fetch", { id: home.url, include_comments: true })).markdown, "홈");
  });
});

describe("댓글과 파일", () => {
  test("페이지와 특정 블록에 댓글을 달고 고친다", async () => {
    notion.children.set(home.id, [{ id: "11111111-1111-4111-8111-111111111111", type: "paragraph", paragraph: { rich_text: [{ type: "text", text: { content: "배차는 30초마다 한다" } }] } }]);
    const comment = await call("notion-create-comment", { page: home.id, text: "좋아요" });
    assert.equal(comment.by, "윤_종휘 (Claude)");
    assert.equal((await call("notion-create-comment", { page: home.id, block_text: "30초마다", text: "왜요?" })).on.type, "block_id");
    await assert.rejects(call("notion-create-comment", { page: home.id, block_text: "없는 문장", text: "?" }), /찾지 못했습니다/);
    assert.equal((await call("notion-get-comments", { page: home.id, include_blocks: true })).comments.length, 2);
    await call("notion-edit-comment", { comment_id: comment.comment_id, action: "update", text: "수정" });
    await call("notion-edit-comment", { comment_id: comment.comment_id, action: "delete" });
    await call("notion-mark-discussion-done", { discussion_id: comment.discussion_id });
  });
  test("이미지를 올려 페이지에 넣고, 큰 파일은 나눠 올린다", async () => {
    const folder = mkdtempSync(join(tmpdir(), "notion-mcp-"));
    writeFileSync(join(folder, "화면.png"), "png");
    writeFileSync(join(folder, "영상.mp4"), Buffer.alloc(21 * 1024 * 1024));
    writeFileSync(join(folder, ".env"), "SECRET=1");
    const textBlock = "11111111-1111-4111-8111-111111111111";
    notion.children.set("글", [{ id: textBlock, type: "paragraph", paragraph: { rich_text: [] } }]);
    const image = await call("notion-upload-file", { path: join(folder, "화면.png"), page: home.id, caption: "화면" });
    assert.equal(notion.children.get(home.id)![0].type, "image");
    const video = await call("notion-upload-file", { path: join(folder, "영상.mp4") });
    assert.equal(notion.uploads.get(video.file_upload_id)!.length, 3);
    await call("notion-upload-file", { url: "https://example.com/a.pdf", page: home.id });
    assert.equal(notion.children.get(home.id)![1].type, "pdf");
    await assert.rejects(call("notion-upload-file", { path: join(folder, ".env") }), /올릴 수 없습니다/);
    assert.match((await call("notion-get-file-url", { block_id: image.block_id })).url, /^https:\/\/files\.example\//);
    await assert.rejects(call("notion-get-file-url", { block_id: textBlock }), /파일 블록이 아닙니다/);
    assert.equal((await call("notion-get-file-url", { block_id: notion.children.get(home.id)![1].id })).url, "https://example.com/a.pdf");
    for (const path of ["/a/.ssh/x.txt", "/a/prod.tfvars", "/a/secrets.json", "/a/server.pem"]) assert.ok(isSensitivePath(path), path);
    assert.ok(!isSensitivePath("/a/회의.v2.pdf"));
  });
});

describe("버전 기록", () => {
  test("고치기 전 내용이 저장되고, 비교하고 되돌릴 수 있다", async () => {
    await setUp();
    const original = `첫 줄\n${"긴 글 😀".repeat(30_000)}\n끝 \`\`\`코드\`\`\``;
    const page = notion.addPage("정책", original);
    const { version_id } = await call("notion-update-page", { page: page.id, command: "replace_content", content: "바뀜" });
    assert.equal((await call("notion-view-version", { version_id })).markdown, original);
    assert.match((await call("notion-compare-versions", { version_id })).diff, /- 첫 줄[\s\S]*\+ 바뀜/);
    const restored = await call("notion-restore-version", { version_id });
    assert.equal(notion.markdown.get(page.id), original);
    await call("notion-restore-version", { version_id: restored.undo_version_id });
    assert.equal(notion.markdown.get(page.id), "바뀜");
    await call("notion-save-version", { page: page.id, note: "수동" });
    const versions = await call("notion-list-versions", { page: page.id });
    assert.equal(versions.length, 4);
    assert.equal(versions[0].saved_before, "수동");
    assert.equal(versions[0].member, "윤_종휘");
  });
  test("작업 공간이 없으면 경고하고, 손상되거나 불완전한 버전은 되돌리지 않는다", async () => {
    const page = notion.addPage("글", "본문");
    assert.match((await call("notion-update-page", { page: page.id, command: "insert_content", content: "추가" })).warning, /notion-setup-team-space/);
    await setUp();
    const { version_id } = await call("notion-save-version", { page: page.id });
    notion.children.get(version_id)![0].code.rich_text[0].text.content = "조작";
    await assert.rejects(call("notion-restore-version", { version_id }), /원본과 다릅니다/);
    notion.unknownBlocks = ["22222222-2222-4222-8222-222222222222"];
    const partial = await call("notion-save-version", { page: page.id });
    assert.match(partial.warning, /되돌릴 수 없습니다/);
    await assert.rejects(call("notion-restore-version", { version_id: partial.version_id }), /일부 블록이 빠진/);
  });
  test("같은 팀 공간을 두 번 만들지 않고, 다른 팀원도 찾아 쓴다", async () => {
    await setUp();
    const teammate = await connect();
    assert.match((await call("notion-setup-team-space", { parent_page: home.id }, teammate)).status, /이미/);
    assert.equal(notion.databases.size, 3);
  });
  test("동시에 준비해도 같은 데이터베이스를 쓰고, 빠진 달력 보기는 다시 만든다", async () => {
    const teammate = await connect();
    await Promise.all([setUp(), call("notion-setup-team-space", { parent_page: home.id }, teammate)]);
    assert.equal([...notion.databases.values()].filter((each) => !each.in_trash).length, 3);
    const page = notion.addPage("글", "본문");
    await call("notion-save-version", { page: page.id });
    await call("notion-save-version", { page: page.id }, teammate);
    assert.equal((await call("notion-list-versions", { page: page.id })).length, 2);
    notion.views.clear();
    assert.equal((await call("notion-check-access")).ok, false);
    assert.deepEqual((await setUp()).created, ["달력 보기"]);
    assert.equal(notion.views.size, 1);
  });
  test("만든 것이 목록에 늦게 나타나면 기다리고, 끝내 안 나타나면 다시 실행해 이어간다", async () => {
    notion.hiddenListings = 2;
    await setUp();
    assert.deepEqual(waits, [1000, 2000]);
    for (const each of [...notion.pages.values()].filter((page) => page.parent.page_id === home.id)) each.in_trash = true;
    for (const each of [...notion.databases.values(), ...notion.sources.values()]) each.in_trash = true;
    const teammate = await connect();
    const again = () => call("notion-setup-team-space", { parent_page: home.id }, teammate);
    notion.hiddenListings = 100;
    await assert.rejects(again(), /다시 실행하면 이어서/);
    notion.hiddenListings = 0;
    await again();
    assert.equal([...notion.databases.values()].filter((each) => !each.in_trash).length, 3);
    assert.equal([...notion.pages.values()].filter((page) => page.parent.page_id === home.id && !page.in_trash).length, 1);
  });
  test("지금 내용을 완전히 저장할 수 없으면 되돌리지 않고, 되찾을 수 없는 속성은 덮어쓰지 않는다", async () => {
    await setUp();
    const files = { 파일: { id: "f", type: "files", files: [] }, 담당: { id: "p", type: "people", people: [] } };
    const page = notion.addPage("글", "처음", undefined, files);
    const { version_id } = await call("notion-save-version", { page: page.id });
    notion.markdown.set(page.id, "나중");
    notion.unknownBlocks = ["22222222-2222-4222-8222-222222222222"];
    await assert.rejects(call("notion-restore-version", { version_id }), /되돌리지 않았습니다/);
    assert.equal(notion.markdown.get(page.id), "나중");
    notion.unknownBlocks = [];
    page.properties["파일"].files = [{ name: "a", type: "external", external: { url: "https://example.com/a" } }];
    page.properties["담당"].people = Array.from({ length: 25 }, (_, id) => ({ object: "user", id: String(id) }));
    assert.deepEqual((await call("notion-restore-version", { version_id })).not_restored_properties.sort(), ["담당", "파일"]);
    assert.equal(page.properties["파일"].files.length, 1);
    notion.failures.push({ status: 400, code: "validation_error", when: (each) => each.method === "PATCH" && Boolean(each.body?.properties?.title) });
    await assert.rejects(call("notion-restore-version", { version_id }), /본문은 되돌렸지만.*undo_version_id [0-9a-f]/);
    assert.deepEqual(toRestorable({ 파일: { type: "files", files: [] } }), { values: { 파일: { files: [] } }, skipped: [] });
  });
  test("바뀐 줄만 보여준다", () => assert.equal(diffLines("a\nb\nc", "a\nx\nc"), "  a\n- b\n+ x\n  c"));
});

describe("수정 제안", () => {
  test("제안은 본문을 바꾸지 않고, 수락하면 반영되고, 두 번 처리할 수 없다", async () => {
    await setUp();
    const page = notion.addPage("규칙", "대기 시간은 30초다.\n요금은 1000원이다.");
    const { suggestion_id } = await call("notion-create-suggested-edit", { page: page.id, old_str: "30초", new_str: "60초", reason: "너무 짧음" });
    assert.match(notion.markdown.get(page.id)!, /30초/);
    assert.match(notion.comments[0].rich_text[0].plain_text, /수정 제안/);
    const { suggestions: [listed] } = await call("notion-list-suggested-edits", { page: page.id });
    assert.deepEqual([listed.oldText, listed.newText, listed.by], ["30초", "60초", "윤_종휘"]);
    const accepted = await call("notion-resolve-suggested-edit", { suggestion_id, decision: "accept" });
    assert.match(notion.markdown.get(page.id)!, /60초/);
    assert.ok(accepted.undo_version_id);
    assert.equal(notion.comments[1].discussion_id, notion.comments[0].discussion_id);
    await assert.rejects(call("notion-resolve-suggested-edit", { suggestion_id, decision: "reject" }), /이미 처리된/);
  });
  test("그 사이 본문이 바뀌면 수락하지 않고, 거절은 본문을 두고 끝낸다", async () => {
    await setUp();
    const page = notion.addPage("규칙", "30초");
    const { suggestion_id } = await call("notion-create-suggested-edit", { page: page.id, old_str: "30초", new_str: "60초" });
    notion.markdown.set(page.id, "45초");
    await assert.rejects(call("notion-resolve-suggested-edit", { suggestion_id, decision: "accept" }), /페이지에 없습니다/);
    await call("notion-resolve-suggested-edit", { suggestion_id, decision: "reject" });
    assert.equal(notion.markdown.get(page.id), "45초");
    assert.equal((await call("notion-list-suggested-edits", { status: "거절" })).suggestions.length, 1);
  });
  const isStatusSave = (status: string) => (each: Json) => each.method === "PATCH" && each.body?.properties?.["상태"]?.select?.name === status;
  test("본문 반영 뒤 상태 저장이 실패하면, 다시 수락해도 본문을 두 번 바꾸지 않는다", async () => {
    await setUp();
    const page = notion.addPage("규칙", "30초");
    const { suggestion_id } = await call("notion-create-suggested-edit", { page: page.id, old_str: "30초", new_str: "130초" });
    notion.failures.push({ status: 500, code: "internal_server_error", when: isStatusSave("수락") });
    await assert.rejects(call("notion-resolve-suggested-edit", { suggestion_id, decision: "accept" }), /본문에는 반영했지만.*undo_version_id: [0-9a-f]/);
    assert.equal((await call("notion-list-suggested-edits")).suggestions[0].status, "반영 중");
    await assert.rejects(call("notion-resolve-suggested-edit", { suggestion_id, decision: "reject" }), /이미 본문에 반영/);
    assert.ok((await call("notion-resolve-suggested-edit", { suggestion_id, decision: "accept" })).undo_version_id);
    assert.equal(notion.markdown.get(page.id), "130초");
  });
  test("본문 수정 응답이 끊기면 반영 여부를 확인하고 이어간다", async () => {
    await setUp();
    const isEdit = (each: Json) => each.method === "PATCH" && each.path.endsWith("/markdown");
    for (const isApplied of [true, false]) {
      const page = notion.addPage("규칙", "30초");
      const { suggestion_id } = await call("notion-create-suggested-edit", { page: page.id, old_str: "30초", new_str: "130초" });
      notion.failures.push({ status: 500, code: "internal_server_error", when: isEdit, isApplied });
      await assert.rejects(call("notion-resolve-suggested-edit", { suggestion_id, decision: "accept" }));
      await call("notion-resolve-suggested-edit", { suggestion_id, decision: "accept" });
      assert.equal(notion.markdown.get(page.id), "130초");
    }
    const page = notion.addPage("규칙", "30초");
    const { suggestion_id } = await call("notion-create-suggested-edit", { page: page.id, old_str: "30초", new_str: "60초" });
    notion.failures.push({ status: 400, code: "validation_error", when: isEdit });
    await assert.rejects(call("notion-resolve-suggested-edit", { suggestion_id, decision: "accept" }));
    assert.equal(notion.pages.get(suggestion_id).properties["상태"].select.name, "대기");
    notion.failures.push({ status: 500, code: "internal_server_error", when: isEdit });
    await assert.rejects(call("notion-resolve-suggested-edit", { suggestion_id, decision: "accept" }));
    notion.markdown.set(page.id, "다른 글");
    await assert.rejects(call("notion-resolve-suggested-edit", { suggestion_id, decision: "accept" }), /알 수 없습니다/);
  });
  test("25개가 넘는 제안도 다음 쪽으로 이어 본다", async () => {
    await setUp();
    const page = notion.addPage("규칙", "30초");
    for (let count = 0; count < 26; count++) await call("notion-create-suggested-edit", { page: page.id, old_str: "30초", new_str: `${count}초` });
    const first = await call("notion-list-suggested-edits");
    assert.equal(first.suggestions.length, 25);
    const second = await call("notion-list-suggested-edits", { cursor: first.next_cursor });
    assert.deepEqual([second.suggestions.length, second.next_cursor], [1, null]);
  });
});

test("팀 일정: 등록, 조회, 수정, 취소", async () => {
  await setUp();
  const { event_id } = await call("notion-calendar-create-event", { title: "스크럼", start: "2026-12-29T10:00", end: "2026-12-29T10:30", attendees: ["가", "나"], location: "회의실" });
  assert.deepEqual(notion.pages.get(event_id).properties["날짜"].date, { start: "2026-12-29T10:00:00", end: "2026-12-29T10:30:00", time_zone: "Asia/Seoul" });
  const range = { from: "2026-12-29", to: "2026-12-29" };
  assert.equal((await call("notion-calendar-list-events", range)).events[0].attendees, "가, 나");
  await call("notion-calendar-update-event", { event_id, start: "2026-12-29T14:00" });
  assert.equal(notion.pages.get(event_id).properties["날짜"].date.end, "2026-12-29T14:30:00");
  assert.deepEqual(fillDates({ end: "2026-12-29T11:00" }, { start: "2026-12-29T01:00:00.000+00:00" }), { start: "2026-12-29T10:00:00", end: "2026-12-29T11:00" });
  assert.deepEqual(fillDates({ end: "2026-12-29T11:00:00+09:00" }, { start: "2026-12-29T10:00:00+09:00" }), { start: "2026-12-29T10:00:00", end: "2026-12-29T11:00:00" });
  await call("notion-calendar-update-event", { event_id, start: "2026-12-29", memo: "종일" });
  assert.deepEqual(notion.pages.get(event_id).properties["날짜"].date, { start: "2026-12-29" });
  await call("notion-calendar-cancel-event", { event_id });
  assert.equal((await call("notion-calendar-list-events", range)).events.length, 0);
  await assert.rejects(call("notion-calendar-cancel-event", { event_id: home.id }), /팀 일정이 아닌/);
});

describe("예외 처리", () => {
  test("토큰 없음, 잘못된 토큰, 권한 부족, 연결 안 된 페이지를 한국어로 알려준다", async () => {
    await assert.rejects(call("notion-fetch", { id: home.id }, await connect("")), /TEAM_NOTION_TOKEN/);
    notion.failures.push({ status: 401, code: "unauthorized" });
    await assert.rejects(call("notion-get-users"), /재발급/);
    notion.failures.push({ status: 403, code: "restricted_resource" });
    await assert.rejects(call("notion-create-comment", { page: home.id, text: "x" }), /Insert comments/);
    await assert.rejects(call("notion-fetch", { id: "0123456789abcdef0123456789abcdef" }), /연결에서 통합을 추가/);
    await assert.rejects(call("notion-fetch", { id: "아무 말" }), /알아볼 수 없습니다/);
  });
  test("한도 초과는 기다렸다 다시 하고, 쓰기 중 서버 오류는 중복을 막기 위해 다시 하지 않는다", async () => {
    notion.failures.push({ status: 429, code: "rate_limited", headers: { "retry-after": "2" } });
    await call("notion-get-users");
    assert.deepEqual(waits, [2000]);
    notion.failures.push({ status: 503, code: "service_unavailable", message: "The change was saved, but" });
    const before = notion.calls.length;
    await assert.rejects(call("notion-create-comment", { page: home.id, text: "x" }), /변경은 저장됐지만/);
    assert.equal(notion.calls.length, before + 1);
  });
  test("연결 진단은 쓰기까지 확인하고 시험 페이지를 치운다", async () => {
    await setUp();
    const result = await call("notion-check-access", { test_parent: home.id });
    assert.equal(result.ok, true, JSON.stringify(result));
    assert.ok([...notion.pages.values()].filter((page) => page.properties.title?.title[0]?.plain_text.includes("연결 시험")).every((page) => page.in_trash));
    notion.failures.push({ status: 403, code: "restricted_resource", when: (each) => each.method === "POST" && each.path === "/v1/comments" });
    const failed = await call("notion-check-access", { test_parent: home.id });
    assert.deepEqual(failed.checks.filter((each: Json) => !each.ok).map((each: Json) => each.name), ["댓글 쓰기 (Insert comments)"]);
  });
  test("토큰은 노션 말고 다른 곳으로 보내지 않고, .env에서 읽는다", () => {
    assert.throws(() => resolveBaseUrl("https://evil.example"));
    assert.throws(() => resolveBaseUrl("http://127.0.0.1.evil.example"));
    const root = mkdtempSync(join(tmpdir(), "notion-env-"));
    writeFileSync(join(root, ".env"), "TEAM_NOTION_TOKEN=from-file\nTEAM_NOTION_MEMBER=종휘\n");
    assert.equal(loadConfig({ TEAM_NOTION_TOKEN: "${TEAM_NOTION_TOKEN}" }, root).token, "from-file");
    assert.equal(loadConfig({ TEAM_NOTION_TOKEN: "from-env" }, root).token, "from-env");
    assert.equal(loadConfig({}, root).memberName, "종휘");
  });
  test("ID 해석과 글자 나누기", () => {
    const id = "01234567-89ab-cdef-0123-456789abcdef", compact = id.replaceAll("-", "");
    for (const input of [id, compact, `https://app.notion.com/p/API-${compact}?v=${"f".repeat(32)}`, `https://www.notion.so/x?p=${compact}`, `collection://${id}`]) assert.equal(parseId(input), id, input);
    assert.equal(parseId(`https://www.notion.so/${"f".repeat(32)}?v=${compact}`, "view"), id);
    const text = `${"가".repeat(1999)}😀끝`;
    assert.equal(chunkText(text).join(""), text);
    assert.ok(chunkText(text).every((part) => part.length <= 2000 && part.isWellFormed()));
  });
});
