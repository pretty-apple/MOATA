import type { Json } from "./client.ts";

const TEXT_LIMIT = 2000;

/** 노션 URL, collection://, 하이픈 없는 ID를 모두 UUID로 바꾼다. */
export function parseId(input: string, kind: "page" | "view" = "page"): string {
  const text = input.trim();
  let target = text;
  if (/^https?:\/\//i.test(text)) {
    const url = new URL(text);
    const peek = kind === "view" ? url.searchParams.get("v") : url.searchParams.get("p");
    if (kind === "view" && !peek) throw new Error(`보기 주소에는 ?v=가 있어야 합니다: ${input}`);
    target = peek ?? url.pathname;
  }
  const matches = target.match(/[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|[0-9a-f]{32}(?![0-9a-f])/gi);
  const found = matches?.at(-1)?.replaceAll("-", "").toLowerCase();
  if (!found) throw new Error(`노션 ID나 주소를 알아볼 수 없습니다: ${input}`);
  return found.replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, "$1-$2-$3-$4-$5");
}

/** 노션의 2000자 제한에 맞춰 나눈다. 이모지(서로게이트 쌍)는 쪼개지 않는다. */
export function chunkText(text: string, size = TEXT_LIMIT): string[] {
  const chunks: string[] = [];
  for (let start = 0; start < text.length; ) {
    let end = Math.min(start + size, text.length);
    const last = text.charCodeAt(end - 1);
    if (end < text.length && last >= 0xd800 && last <= 0xdbff) end--;
    chunks.push(text.slice(start, end));
    start = end;
  }
  return chunks;
}

export const richText = (text: string): Json[] => chunkText(text).map((content) => ({ type: "text", text: { content } }));
export const plainText = (items: Json[] | undefined): string => (items ?? []).map((item) => item.plain_text ?? item.text?.content ?? "").join("");

export const escapeMarkdown = (text: string) => text.replace(/[\\`*_~$[\]<>{}|^]/g, "\\$&").replace(/\s*\n\s*/g, " ");

export function parseIcon(icon: string | undefined): Json {
  if (icon === undefined) return undefined;
  if (icon === "none") return null;
  if (/^https:\/\//.test(icon)) return { type: "external", external: { url: icon } };
  if (icon.startsWith("upload:")) return { type: "file_upload", file_upload: { id: icon.slice(7) } };
  return { type: "emoji", emoji: icon };
}

export function parseCover(cover: string | undefined): Json {
  if (cover === undefined) return undefined;
  if (cover === "none") return null;
  if (cover.startsWith("upload:")) return { type: "file_upload", file_upload: { id: cover.slice(7) } };
  return { type: "external", external: { url: cover } };
}

export function parseDate(value: Json, defaultZone = "Asia/Seoul"): Json {
  const { start, end, time_zone } = typeof value === "string" ? { start: value } as Json : value;
  if (!start) throw new Error("날짜에는 start가 필요합니다.");
  const kindOf = (text: string) => (!/T\d/.test(text) ? "date" : /(Z|[+-]\d\d:?\d\d)$/.test(text) ? "offset" : "local");
  if (end && kindOf(start) !== kindOf(end)) throw new Error("start와 end의 형식을 맞추세요. 둘 다 날짜만 쓰거나, 둘 다 시간까지 쓰세요.");
  const withSeconds = (text: string) => text.replace(/(T\d\d:\d\d)$/, "$1:00");
  return { start: withSeconds(start), ...(end ? { end: withSeconds(end) } : {}), ...(kindOf(start) === "local" ? { time_zone: time_zone ?? defaultZone } : {}) };
}

const asList = (value: Json): Json[] => (Array.isArray(value) ? value : [value]);

/** "진행 중" 같은 간단한 값을 노션 속성 형식으로 바꾼다. 노션 원본 형식은 그대로 통과시킨다. */
export function toPropertyValue(type: string, value: Json): Json {
  if (value && typeof value === "object" && !Array.isArray(value) && type in value) return { [type]: value[type] };
  const isEmpty = value === null;
  switch (type) {
    case "title": case "rich_text": return { [type]: isEmpty ? [] : richText(String(value)) };
    case "number": {
      if (isEmpty) return { number: null };
      const number = typeof value === "string" && value.trim() === "" ? NaN : Number(value);
      if (!Number.isFinite(number)) throw new Error(`숫자가 아닙니다: ${value}`);
      return { number };
    }
    case "checkbox": return { checkbox: value === true || value === "true" || value === "__YES__" };
    case "select": case "status": return { [type]: isEmpty ? null : { name: String(value) } };
    case "multi_select": return { multi_select: isEmpty ? [] : asList(value).map((name) => ({ name: String(name) })) };
    case "date": return { date: isEmpty ? null : parseDate(value) };
    case "people": return { people: isEmpty ? [] : asList(value).map((id) => ({ object: "user", id: parseId(String(id)) })) };
    case "relation": return { relation: isEmpty ? [] : asList(value).map((id) => ({ id: parseId(String(id)) })) };
    case "url": case "email": case "phone_number": return { [type]: isEmpty ? null : String(value) };
    case "files": return {
      files: isEmpty ? [] : asList(value).map((file) => {
        if (typeof file === "string") return { name: file.slice(-100), type: "external", external: { url: file } };
        if (file.file_upload_id) return { type: "file_upload", file_upload: { id: file.file_upload_id }, ...(file.name ? { name: file.name } : {}) };
        return file.url ? { name: file.name ?? file.url.slice(-100), type: "external", external: { url: file.url } } : file;
      }),
    };
    default: throw new Error(`${type} 속성은 노션이 자동으로 계산하거나 API로 쓸 수 없습니다.`);
  }
}

export function toProperties(values: Record<string, Json>, schema: Record<string, Json>): Record<string, Json> {
  return Object.fromEntries(Object.entries(values).map(([name, value]) => {
    const key = schema[name] ? name : name === "title" ? Object.keys(schema).find((each) => schema[each].type === "title") : undefined;
    if (!key) throw new Error(`"${name}" 속성이 없습니다. 있는 속성: ${Object.keys(schema).join(", ")}`);
    try { return [key, toPropertyValue(schema[key].type, value)]; }
    catch (error) { throw new Error(`"${key}" 속성: ${(error as Error).message}`); }
  }));
}

/** "select" 또는 { type: "select", options: ["높음"] } 같은 간단한 정의를 노션 형식으로 바꾼다. */
export function toPropertySchema(definition: Json): Json {
  if (definition === null) return null;
  if (typeof definition === "string") return { [definition]: {} };
  const { type, options, description, ...rest } = definition;
  if (!type || type in definition) return definition;
  const config: Json = { ...rest };
  if (options) config.options = options.map((option: Json) => (typeof option === "string" ? { name: option } : option));
  if (type === "relation") {
    config.data_source_id = parseId(config.data_source_id);
    if (!config.single_property && !config.dual_property) Object.assign(config, { type: "single_property", single_property: {} });
  }
  return { [type]: config, ...(description ? { description } : {}) };
}

export function fromProperty(property: Json): Json {
  const value = property[property.type];
  switch (property.type) {
    case "title": case "rich_text": return plainText(value);
    case "select": case "status": return value?.name ?? null;
    case "multi_select": return value.map((option: Json) => option.name);
    case "people": return value.map((person: Json) => ({ id: person.id, name: person.name ?? null }));
    case "created_by": case "last_edited_by": return { id: value?.id, name: value?.name ?? null };
    case "relation": return property.has_more ? { ids: value.map((each: Json) => each.id), has_more: true } : value.map((each: Json) => each.id);
    case "files": return value.map((file: Json) => ({ name: file.name, url: file.external?.url ?? file.file?.url }));
    case "formula": return value?.[value.type] ?? null;
    case "rollup": return value?.type === "array" ? value.array.map(fromProperty) : value?.[value.type] ?? null;
    case "unique_id": return value ? [value.prefix, value.number].filter((part) => part != null).join("-") : null;
    default: return value ?? null;
  }
}

export const titleOf = (item: Json): string =>
  plainText(item.title) || plainText((Object.values(item.properties ?? {}) as Json[]).find((property) => property.type === "title")?.title) || item.name || "(제목 없음)";

export const summarizePage = (page: Json) => ({
  id: page.id, url: page.url, title: titleOf(page), last_edited_time: page.last_edited_time,
  ...(page.in_trash ? { in_trash: true } : {}),
});

export const describePage = (page: Json) => ({
  ...summarizePage(page), parent: page.parent, icon: page.icon ?? null, is_locked: page.is_locked,
  properties: Object.fromEntries(Object.entries(page.properties ?? {}).map(([name, property]) => [name, fromProperty(property)])),
});

function toRichTextRequest(item: Json): Json {
  const { href: _href, plain_text, annotations, type } = item;
  if (type === "text") return { type, text: { content: item.text.content, link: item.text.link ? { url: item.text.link.url } : null }, annotations };
  if (type === "equation") return { type, equation: { expression: item.equation.expression }, annotations };
  const mention = item.mention;
  if (type === "mention" && ["user", "page", "database"].includes(mention?.type)) return { type, mention: { type: mention.type, [mention.type]: { id: mention[mention.type].id } }, annotations };
  if (type === "mention" && mention?.type === "date") return { type, mention: { type: "date", date: mention.date }, annotations };
  return { type: "text", text: { content: plain_text ?? "" }, annotations };
}

const MAX_REFERENCES = 25; // 페이지를 읽을 때 사람과 언급은 이만큼만 오고, 잘렸다는 표시가 없다

/** 읽은 속성을 다시 쓸 수 있는 형식으로 바꾼다. 되살릴 수 없는 속성은 skipped에 담는다. */
export function toRestorable(properties: Record<string, Json>): { values: Record<string, Json>; skipped: string[] } {
  const values: Record<string, Json> = {};
  const skipped: string[] = [];
  for (const [name, property] of Object.entries(properties)) {
    const value = property[property.type];
    switch (property.type) {
      case "title": case "rich_text":
        if (value.filter((item: Json) => item.type === "mention").length >= MAX_REFERENCES) skipped.push(name);
        else values[name] = { [property.type]: value.map(toRichTextRequest) };
        break;
      case "number": case "checkbox": case "url": case "email": case "phone_number": case "date": values[name] = { [property.type]: value }; break;
      case "select": case "status": values[name] = { [property.type]: value ? { name: value.name } : null }; break;
      case "multi_select": values[name] = { multi_select: value.map((option: Json) => ({ name: option.name })) }; break;
      case "people":
        if (value.length >= MAX_REFERENCES) skipped.push(name);
        else values[name] = { people: value.map((person: Json) => ({ object: "user", id: person.id })) };
        break;
      case "relation":
        if (property.has_more) skipped.push(name);
        else values[name] = { relation: value.map((each: Json) => ({ id: each.id })) };
        break;
      case "files":
        if (value.length) skipped.push(name);
        else values[name] = { files: [] };
        break;
      default: break; // 수식, 롤업, 생성일처럼 노션이 계산하는 값
    }
  }
  return { values, skipped };
}
