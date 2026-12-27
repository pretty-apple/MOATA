import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { createServer, type IncomingMessage } from "node:http";
import type { AddressInfo } from "node:net";
import { Ajv2020 } from "ajv/dist/2020.js";
import addFormats from "ajv-formats";

type Json = any;
export type Call = { method: string; path: string; body: Json; query: URLSearchParams; headers: IncomingMessage["headers"] };
type Failure = { status: number; code: string; message?: string; headers?: Record<string, string>; when?: (call: Call) => boolean; isApplied?: boolean };

/** 노션 공식 OpenAPI 명세로 요청을 검사한다. NOTION_OPENAPI_PATH가 없으면 건너뛴다. */
function loadValidator() {
  const path = process.env.NOTION_OPENAPI_PATH;
  if (!path) return undefined;
  const spec = JSON.parse(readFileSync(path, "utf8"));
  const ajv = new Ajv2020({ strict: false, allErrors: false, validateFormats: true });
  (addFormats as Json)(ajv);
  // 명세에는 date로만 적혀 있지만 노션 문서는 시각도 허용한다. (page-property-values 문서의 Date)
  ajv.addFormat("date", /^\d{4}-\d\d-\d\d(T\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)?)?$/);
  ajv.addSchema(spec, "notion");
  const routes = Object.keys(spec.paths).map((route) => ({ route, pattern: new RegExp(`^${route.replace(/\{[^}]+\}/g, "[^/]+")}$`), size: route.split("{").length })).sort((a, b) => a.size - b.size);
  return (call: Call): string | undefined => {
    const match = routes.find(({ route, pattern }) => pattern.test(call.path) && spec.paths[route][call.method.toLowerCase()]);
    if (!match) return `명세에 없는 주소: ${call.method} ${call.path}`;
    const operation = spec.paths[match.route][call.method.toLowerCase()];
    const allowed = (operation.parameters ?? []).map((each: Json) => (each.$ref ? each.$ref.split("/").slice(1).reduce((node: Json, key: string) => node[key], spec) : each)).filter((each: Json) => each.in === "query").map((each: Json) => each.name);
    for (const name of call.query.keys()) if (!allowed.includes(name)) return `명세에 없는 쿼리: ${name}`;
    if (!operation.requestBody?.content?.["application/json"]) return undefined;
    const pointer = ["paths", match.route, call.method.toLowerCase(), "requestBody", "content", "application/json", "schema"].map((part) => encodeURIComponent(part.replaceAll("~", "~0").replaceAll("/", "~1"))).join("/");
    const validate = ajv.getSchema(`notion#/${pointer}`)!;
    return validate(call.body ?? {}) ? undefined : `${call.method} ${call.path}: ${ajv.errorsText(validate.errors)} ← ${JSON.stringify(call.body).slice(0, 400)}`;
  };
}

const text = (items: Json[] = []) => items.map((item) => ({ ...item, plain_text: item.text?.content ?? "" }));

export class FakeNotion {
  readonly calls: Call[] = [];
  readonly schemaErrors: string[] = [];
  readonly isValidating: boolean;
  pages = new Map<string, Json>();
  markdown = new Map<string, string>();
  children = new Map<string, Json[]>();
  databases = new Map<string, Json>();
  sources = new Map<string, Json>();
  comments: Json[] = [];
  uploads = new Map<string, number[]>();
  failures: Failure[] = [];
  unknownBlocks: string[] = [];
  views = new Map<string, Json>();
  searchPageSize = 1000;
  hiddenListings = 0; // 새로 만든 것이 하위 목록에 늦게 나타나는 횟수
  beforeEdit?: () => void; // 읽기와 고치기 사이에 다른 사람이 고친 상황
  baseUrl = "";
  private clock = Date.parse("2026-12-28T00:00:00Z");
  private readonly validate = loadValidator();
  private readonly http = createServer((request, response) => void this.handle(request).then(({ status, body, headers }) => {
    response.writeHead(status, { "content-type": "application/json", ...headers }).end(JSON.stringify(body));
  }));

  constructor() { this.isValidating = Boolean(this.validate); }
  async start() { await new Promise<void>((resolve) => this.http.listen(0, "127.0.0.1", resolve)); this.baseUrl = `http://127.0.0.1:${(this.http.address() as AddressInfo).port}`; return this; }
  stop() { this.http.closeAllConnections(); this.http.close(); }
  private now() { return new Date((this.clock += 1000)).toISOString(); }

  addPage(title: string, markdown = "", parent: Json = { type: "workspace", workspace: true }, properties: Json = {}): Json {
    const id = randomUUID();
    const page = {
      object: "page", id, url: `https://app.notion.com/p/${id.replaceAll("-", "")}`, parent, icon: null, cover: null, in_trash: false, is_locked: false,
      created_time: this.now(), last_edited_time: this.now(), properties: { title: { id: "title", type: "title", title: text([{ type: "text", text: { content: title } }]) }, ...properties },
    };
    this.pages.set(id, page); this.markdown.set(id, markdown); this.children.set(id, []);
    this.children.get(parent.page_id)?.push({ id, type: "child_page", child_page: { title } });
    return page;
  }

  private async handle(request: IncomingMessage): Promise<{ status: number; body: Json; headers?: Record<string, string> }> {
    const chunks: Buffer[] = [];
    for await (const chunk of request) chunks.push(chunk as Buffer);
    const rawBody = Buffer.concat(chunks);
    const url = new URL(request.url!, "http://fake");
    const isJson = request.headers["content-type"]?.includes("json");
    const call: Call = { method: request.method!, path: url.pathname, query: url.searchParams, headers: request.headers, body: isJson && rawBody.length ? JSON.parse(rawBody.toString()) : undefined };
    this.calls.push(call);
    const problem = this.validate?.(call);
    if (problem) { this.schemaErrors.push(problem); return { status: 400, body: { code: "validation_error", message: problem } }; }
    const failing = this.failures.findIndex((each) => !each.when || each.when(call));
    if (failing >= 0) {
      const [{ status, code, message, headers, isApplied }] = this.failures.splice(failing, 1);
      if (isApplied) this.route(call, rawBody);
      return { status, body: { code, message: message ?? code }, headers };
    }
    const result = this.route(call, rawBody);
    return result === undefined ? { status: 404, body: { code: "object_not_found", message: "Could not find object" } } : typeof result.status === "number" ? result : { status: 200, body: result };
  }

  private fill(properties: Json, schema?: Json): Json {
    return Object.fromEntries(Object.entries((schema ?? properties) as Json).map(([name, definition]: [string, Json]) => {
      const given = properties[name];
      const type = definition.type ?? Object.keys(given)[0];
      const value = given?.[type] ?? (["title", "rich_text", "multi_select", "people", "relation", "files"].includes(type) ? [] : null);
      return [name, { id: definition.id ?? name, type, [type]: ["title", "rich_text"].includes(type) ? text(value) : value }];
    }));
  }

  private addSource(databaseId: string, title: Json[], definitions: Json): Json {
    const id = randomUUID();
    const properties = Object.fromEntries(Object.entries(definitions as Json).map(([name, definition]: [string, Json]) => {
      const type = Object.keys(definition).find((key) => key !== "description")!;
      return [name, { id: type === "title" ? "title" : encodeURIComponent(name.slice(0, 2) + ":"), name, type, [type]: definition[type] }];
    }));
    const source = { object: "data_source", id, title: text(title), parent: { type: "database_id", database_id: databaseId }, properties, created_time: this.now(), in_trash: false };
    this.sources.set(id, source);
    return source;
  }

  private matches(page: Json, filter: Json): boolean {
    if (!filter) return true;
    if (filter.and) return filter.and.every((each: Json) => this.matches(page, each));
    if (filter.or) return filter.or.some((each: Json) => this.matches(page, each));
    const property = page.properties[filter.property];
    const plain = (property?.rich_text ?? []).map((item: Json) => item.plain_text).join("");
    if (filter.rich_text) return plain === filter.rich_text.equals;
    if (filter.select) return "equals" in filter.select ? property.select?.name === filter.select.equals : property.select?.name !== filter.select.does_not_equal;
    if (filter.date) return filter.date.on_or_after ? property.date.start >= filter.date.on_or_after : property.date.start.slice(0, 10) <= filter.date.on_or_before.slice(0, 10);
    return true;
  }

  private route({ method, path, body, query }: Call, rawBody: Buffer): Json {
    const [, , kind, id, action] = path.split("/");
    const route = `${method} ${kind}${action ? `/${action}` : ""}`;
    const list = (results: Json[], size = Infinity) => {
      const start = Number((body?.start_cursor ?? query.get("start_cursor") ?? "0").slice(-12)), end = start + size;
      const hasMore = results.length > end;
      return { object: "list", results: results.slice(start, end), has_more: hasMore, next_cursor: hasMore ? `00000000-0000-4000-8000-${String(end).padStart(12, "0")}` : null };
    };
    // 노션은 올린 파일을 내려받기 주소가 있는 file 형식으로 바꿔 돌려준다
    const stored = (block: Json) => {
      const { file_upload, ...rest } = block[block.type];
      return { id: randomUUID(), ...block, ...(file_upload ? { [block.type]: { ...rest, type: "file", file: { url: `https://files.example/${file_upload.id}`, expiry_time: this.now() } } } : {}) };
    };
    const page = this.pages.get(id);
    if (path === "/v1/users/me") return { object: "user", id: randomUUID(), name: "모아타 MCP", type: "bot", bot: { workspace_name: "모아타" } };
    if (path === "/v1/users") return list([{ id: randomUUID(), name: "소유자", type: "person" }]);
    if (path === "/v1/search") {
      const all = [...this.pages.values(), ...this.sources.values()].filter((each) => !each.in_trash && (!body.filter?.value || each.object === body.filter.value));
      const name = (each: Json) => (each.title ?? (Object.values(each.properties) as Json[]).find((property) => property.type === "title")?.title ?? []).map((item: Json) => item.plain_text).join("");
      return list(all.filter((each) => name(each).includes(body.query ?? "")), this.searchPageSize);
    }
    switch (route) {
      case "POST pages": {
        const source = this.sources.get(body.parent.data_source_id);
        if (!source && !this.pages.has(body.parent.page_id)) return undefined;
        const created = this.addPage((body.properties.title?.title ?? [])[0]?.text.content ?? "", body.markdown ?? "", { type: body.parent.type, ...body.parent });
        Object.assign(created, { properties: this.fill(body.properties, source?.properties), icon: body.icon ?? null, cover: body.cover ?? null });
        this.children.set(created.id, (body.children ?? []).map(stored));
        return created;
      }
      case "GET pages": return page;
      case "PATCH pages": {
        if (!page) return undefined;
        const { properties, template: _template, ...rest } = body;
        if (properties) Object.assign(page.properties, this.fill(properties, Object.fromEntries(Object.keys(properties).map((name) => [name, page.properties[name] ?? {}]))));
        Object.assign(page, rest, { last_edited_time: this.now() });
        return page;
      }
      case "POST pages/move": if (page) page.parent = body.parent; return page;
      case "GET pages/markdown": return page && { object: "page_markdown", id, markdown: this.markdown.get(id), truncated: false, unknown_block_ids: this.unknownBlocks };
      case "PATCH pages/markdown": {
        if (!page) return undefined;
        this.beforeEdit?.();
        let markdown = this.markdown.get(id)!;
        const warnings: Json[] = [];
        const before = markdown;
        if (body.type === "replace_content") markdown = body.replace_content.new_str;
        if (body.type === "insert_content") {
          const { content, position } = body.insert_content;
          markdown = position.type === "start" ? `${content}\n${markdown}` : position.type === "end" ? `${markdown}\n${content}` : markdown.replace(position.anchor, () => (position.type === "after_content" ? `${position.anchor}\n${content}` : `${content}\n${position.anchor}`));
        }
        const updates = body.update_content?.content_updates ?? [];
        if (updates.length && !updates.some((each: Json) => markdown.includes(each.old_str))) return { status: 400, body: { code: "validation_error", message: "No content matched old_str" } };
        for (const { old_str, new_str } of updates) {
          if (!markdown.includes(old_str)) warnings.push({ code: "no_match", message: old_str });
          markdown = markdown.replace(old_str, () => new_str);
        }
        const lost = [...before.matchAll(/<page url="([^"]+)"/g)].some(([, url]) => !markdown.includes(url));
        if (lost && !(body[body.type].allow_deleting_content)) return { status: 400, body: { code: "validation_error", message: "This would delete child pages" } };
        this.markdown.set(id, markdown);
        page.last_edited_time = this.now();
        return { object: "page_markdown", id, markdown, truncated: false, unknown_block_ids: [], ...(warnings.length ? { warnings } : {}) };
      }
      case "GET blocks": return [...this.children.values()].flat().find((block) => block.id === id);
      case "GET blocks/children": return list((this.children.get(id) ?? []).filter((block) => !(block.type.startsWith("child_") && this.hiddenListings-- > 0) && !(this.pages.get(block.id) ?? this.databases.get(block.id))?.in_trash).map((block) => ({ has_children: false, ...block, [block.type]: { ...block[block.type], rich_text: text(block[block.type]?.rich_text) } })));
      case "PATCH blocks/children": {
        const added = body.children.map(stored);
        this.children.get(id)?.push(...added);
        return list(added);
      }
      case "POST databases": {
        const databaseId = randomUUID();
        const source = this.addSource(databaseId, body.title, body.initial_data_source.properties);
        const database = { object: "database", id: databaseId, url: `https://app.notion.com/p/${databaseId.replaceAll("-", "")}`, title: text(body.title), description: text(body.description), parent: body.parent, is_inline: body.is_inline, data_sources: [{ id: source.id, name: "" }] };
        this.databases.set(databaseId, database);
        this.children.get(body.parent.page_id)?.push({ id: databaseId, type: "child_database", child_database: { title: database.title[0].plain_text } });
        return database;
      }
      case "GET databases": return this.databases.get(id);
      case "PATCH databases": { const database = this.databases.get(id); if (body.in_trash) this.sources.get(database.data_sources[0].id).in_trash = true; return database && Object.assign(database, body, body.title ? { title: text(body.title) } : {}); }
      case "GET data_sources": return this.sources.get(id);
      case "PATCH data_sources": {
        const source = this.sources.get(id);
        for (const [name, definition] of Object.entries((body.properties ?? {}) as Json) as [string, Json][]) {
          if (definition === null) delete source.properties[name];
          else if (definition.name) { source.properties[definition.name] = source.properties[name]; delete source.properties[name]; }
          else { const type = Object.keys(definition)[0]; source.properties[name] = { id: name, type, [type]: definition[type] }; }
        }
        return source;
      }
      case "GET data_sources/templates": return { templates: [], has_more: false, next_cursor: null };
      case "POST data_sources/query": {
        const rows = [...this.pages.values()].filter((each) => each.parent.data_source_id === id && !each.in_trash && this.matches(each, body.filter));
        const wanted = query.getAll("filter_properties");
        return list((body.sorts?.[0]?.direction === "descending" ? rows.reverse() : rows).map((row) => ({ ...row, properties: Object.fromEntries(Object.entries(row.properties as Json).filter(([name]) => wanted.includes(decodeURIComponent(this.sources.get(id).properties[name].id)))) })), body.page_size);
      }
      case "POST views": { const view = { object: "view", id: randomUUID(), ...body }; this.views.set(view.id, view); return view; }
      case "PATCH views": return Object.assign(this.views.get(id), body);
      case "DELETE views": { const view = this.views.get(id); this.views.delete(id); return view; }
      case "GET views": return id ? this.views.get(id) : list([...this.views.values()].filter((view) => view.data_source_id === query.get("data_source_id")).map((view) => ({ object: "view", id: view.id })));
      case "POST views/queries": return { object: "view_query", id: randomUUID(), total_count: 1, results: [{ object: "page", id: [...this.pages.keys()][0] }], has_more: false, next_cursor: null };
      case "POST comments": {
        const comment = { object: "comment", id: randomUUID(), discussion_id: body.discussion_id ?? randomUUID(), parent: body.parent, rich_text: text([{ type: "text", text: { content: body.markdown } }]), display_name: { type: "custom", resolved_name: body.display_name?.custom?.name }, created_time: this.now() };
        this.comments.push(comment);
        return comment;
      }
      case "GET comments": return list(this.comments.filter((comment) => Object.values(comment.parent ?? {}).includes(query.get("block_id"))));
      case "PATCH comments": case "DELETE comments": return this.comments.find((comment) => comment.id === id);
      case "POST file_uploads": { const uploadId = randomUUID(); this.uploads.set(uploadId, []); return { object: "file_upload", id: uploadId, status: "pending" }; }
      case "POST file_uploads/send": this.uploads.get(id)!.push(rawBody.length); return { id, status: "uploaded" };
      case "POST file_uploads/complete": return { id, status: "uploaded" };
      case "POST blocks/query": return list([]);
      default: return undefined;
    }
  }
}
