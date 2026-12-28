import type { Json, NotionClient } from "./client.ts";
import { parseDate, richText, titleOf } from "./format.ts";
import { readRow, type Hub } from "./hub.ts";
import type { Pages } from "./pages.ts";

export type EventInput = { title?: string; start?: string; end?: string; attendees?: string[]; location?: string; memo?: string };

/** 노션 캘린더 API가 없어 팀 일정을 노션 데이터베이스와 달력 보기로 관리한다. */
export class TeamCalendar {
  constructor(private readonly client: NotionClient, private readonly pages: Pages, private readonly hub: Hub) {}

  async list(from: string, to: string, includeCancelled: boolean): Promise<Json> {
    const dataSource = await this.hub.need("calendar");
    const conditions: Json[] = [{ property: "날짜", date: { on_or_after: from } }, { property: "날짜", date: { on_or_before: to } }];
    if (!includeCancelled) conditions.push({ property: "상태", select: { does_not_equal: "취소" } });
    const { items, hasMore } = await this.client.collect((start_cursor) =>
      this.pages.query(dataSource, { filter: { and: conditions }, sorts: [{ property: "날짜", direction: "ascending" }], page_size: 100, start_cursor }), 300);
    return { events: items.map(describeEvent), has_more: hasMore };
  }

  async create(input: EventInput): Promise<Json> {
    const dataSource = await this.hub.need("calendar");
    const event = await this.pages.create({
      parent: { type: "data_source_id", data_source_id: dataSource.id },
      properties: { ...eventProperties(input), 상태: { select: { name: "예정" } }, 등록자: { rich_text: richText(this.client.config.memberName) } },
    });
    return { status: "일정을 등록했습니다.", event_id: event.id, url: event.url };
  }

  async update(eventId: string, input: EventInput): Promise<Json> {
    const event = await this.requireEvent(eventId);
    await this.pages.update(eventId, { properties: eventProperties({ ...input, ...fillDates(input, readRow(event)["날짜"]) }) });
    return { status: "일정을 수정했습니다.", event_id: eventId };
  }

  async cancel(eventId: string): Promise<Json> {
    const event = await this.requireEvent(eventId);
    await this.pages.update(eventId, { properties: { 상태: { select: { name: "취소" } } } });
    return { status: `"${titleOf(event)}" 일정을 취소로 표시했습니다. 기록은 남아 있습니다.`, event_id: eventId };
  }

  private async requireEvent(eventId: string): Promise<Json> {
    const [dataSource, event] = await Promise.all([this.hub.need("calendar"), this.pages.retrieve(eventId)]);
    if (event.parent?.data_source_id !== dataSource.id) throw new Error("팀 일정이 아닌 페이지입니다. notion-calendar-list-events에서 event_id를 확인하세요.");
    return event;
  }
}

const KOREA_OFFSET_MS = 9 * 60 * 60 * 1000;
const hasTime = (text: string) => text.includes("T");
/** 노션이 돌려준 시각(+09:00 등)을 한국 시간 표기로 바꾼다. 시간대가 없으면 이미 한국 시간이다. */
const toKoreaTime = (text: string) =>
  !hasTime(text) || !/(Z|[+-]\d\d:?\d\d)$/.test(text) ? text : new Date(Date.parse(text) + KOREA_OFFSET_MS).toISOString().slice(0, 19);
const toMs = (text: string) => Date.parse(hasTime(text) ? `${text.slice(0, 19)}Z` : text);

/** 시작이나 종료 중 하나만 바꿀 때 나머지를 채운다. 시작만 옮기면 일정 길이를 유지한다. */
export function fillDates({ start, end }: EventInput, saved: Json): { start?: string; end?: string } {
  if (!saved || (start && end) || (!start && !end)) return { start, end };
  const savedStart = toKoreaTime(saved.start);
  if (!start) return { start: savedStart, end: toKoreaTime(end!) };
  if (!saved.end || hasTime(start) !== hasTime(savedStart)) return { start };
  const moved = new Date(toMs(toKoreaTime(start)) + toMs(toKoreaTime(saved.end)) - toMs(savedStart)).toISOString();
  return { start: toKoreaTime(start), end: moved.slice(0, hasTime(start) ? 19 : 10) };
}

const describeEvent = (page: Json) => {
  const row = readRow(page);
  return { event_id: page.id, title: row["일정"], date: row["날짜"], attendees: row["참석자"], location: row["장소"], memo: row["메모"], status: row["상태"], by: row["등록자"] };
};

function eventProperties({ title, start, end, attendees, location, memo }: EventInput): Record<string, Json> {
  const text = (value: string) => ({ rich_text: richText(value) });
  return {
    ...(title !== undefined ? { 일정: { title: richText(title) } } : {}),
    ...(start ? { 날짜: { date: parseDate({ start, end }) } } : {}),
    ...(attendees ? { 참석자: text(attendees.join(", ")) } : {}),
    ...(location !== undefined ? { 장소: text(location) } : {}),
    ...(memo !== undefined ? { 메모: text(memo) } : {}),
  };
}
