import { useCallback, useEffect, useState, type ReactNode } from 'react'
import type { Operator } from '../api/client.ts'
import {
  customerPath, koreanPeriod, pagePath, start,
  type Call, type Case, type Customer, type CustomerDetail as Detail, type Order, type Page, type Result, type Trip,
} from '../api/customers.ts'
import { useSearch } from '../api/useSearch.ts'
import { Back, Badge, Choice, Facts, Failed, Filter, Icon, Pages, Table, Title } from '../components.tsx'
import { label, time, won } from '../labels.ts'

const RELATIONS: Record<string, string> = { REPORTER: '접수자', SUBJECT: '신고 대상' } // 공통 표시는 '접수한 기사'라 고객에게 맞지 않는다

const callStatus = (code: string) => (code === 'REQUESTED' ? '배차 대기' : label(code))
const verified = (done: boolean) => (done ? '확인됨' : '확인 안 됨')
const tripLink = (id: string) => <a href={`#trips/${encodeURIComponent(id)}`}>{id}</a>

type Columns<T> = Record<string, (item: T) => ReactNode>

/** 지금 주소의 결과만 준다. 403이면 결과 대신 onDenied를 불러 고객 자료를 모두 닫게 한다. */
function useLatest<T>(path: string, onDenied: () => void, isExpected?: (data: T) => boolean) {
  const [tries, setTries] = useState(0)
  const [seen, setSeen] = useState<{ key: string; result: Result<T> }>()
  const key = `${tries} ${path}`

  useEffect(
    () => start<T>(path, (result) => (result.failure?.status === 403 ? onDenied() : setSeen({ key, result })), isExpected),
    [key, path, onDenied, isExpected],
  )
  return { result: seen?.key === key ? seen.result : undefined, retry: () => setTries((n) => n + 1) }
}

/** 권한이 거부되면 children을 없애 화면의 고객 자료를 지운다. 다시 조회하면 처음부터 새로 읽는다. */
function Guarded({ children }: { children: (onDenied: () => void) => ReactNode }) {
  const [isDenied, setDenied] = useState(false)
  const onDenied = useCallback(() => setDenied(true), [])
  if (!isDenied) return children(onDenied)
  return (
    <>
      <Failed message="조회 권한이 없어 고객 정보를 화면에서 지웠습니다." retry={() => setDenied(false)} />
      <p className="sub">담당 관리자에게 권한을 확인해 주세요. 권한이 바뀌었다면 이 페이지를 새로고침한 뒤 다시 조회합니다.</p>
    </>
  )
}

function Rows<T>({ name, icon, path, query, columns, onDenied }: { name: string; icon: string; path: string; query: string; columns: Columns<T>; onDenied: () => void }) {
  const [page, setPage] = useState(1)
  const { result, retry } = useLatest<Page<T>>(pagePath(path, query, page), onDenied)
  const data = result?.failure ? undefined : result?.data

  return (
    <>
      <Title icon={icon} title={name}>{data && <p role="status">모두 {data.total_count.toLocaleString('ko-KR')}건</p>}</Title>
      {result?.failure ? <Failed message={result.failure.message} retry={retry} /> : !data ? <p aria-busy="true">불러오고 있어요</p> : (
        <>
          <Table<T> name={name} icon={icon} items={data.items} columns={columns} />
          <Pages page={page} last={Math.ceil(data.total_count / data.size)} onMove={setPage} />
        </>
      )}
    </>
  )
}

export function Customers() {
  return (
    <>
      <h1>고객</h1>
      <p className="sub">고객번호, 이름, 휴대폰 끝 네 자리로 고객을 찾습니다. 고객번호를 누르면 상세를 봅니다.</p>
      <Guarded>{(onDenied) => <Search onDenied={onDenied} />}</Guarded>
    </>
  )
}

/** 조건을 입력칸과 함께 Guarded 안에 둔다. 403 뒤 다시 시도하면 둘 다 비어 있어 보이는 조건과 보내는 조건이 같다. */
function Search({ onDenied }: { onDenied: () => void }) {
  const { query, turn, onSearch } = useSearch()
  return (
    <>
      <Filter onSearch={onSearch}>
        <label>고객번호 또는 이름<input name="keyword" maxLength={50} placeholder="U-0001, 이름" autoComplete="off" /></label>
        <label>휴대폰 끝 네 자리<input name="phone_last4" inputMode="numeric" pattern="[0-9]{4}" maxLength={4} title="숫자 네 자리" autoComplete="off" /></label>
        <Choice name="status" title="계정" codes={['ACTIVE', 'SUSPENDED', 'WITHDRAWN']} />
        <label>가입 시작일<input type="date" name="joined_from" max="9999-12-30" /></label>
        <label>가입 종료일<input type="date" name="joined_to" max="9999-12-30" /></label>
      </Filter>
      <section className="card">
        <Rows<Customer>
          key={turn}
          name="고객 목록"
          icon="people"
          path="/customers"
          query={query}
          onDenied={onDenied}
          columns={{
            고객번호: (c) => <a href={`#customers/${encodeURIComponent(c.customer_id)}`}>{c.customer_no}</a>,
            이름: (c) => c.display_name,
            휴대폰: (c) => c.phone ?? '연락처 없음',
            계정: (c) => <Badge code={c.status} />,
            가입: (c) => time(c.joined_at),
          }}
        />
      </section>
    </>
  )
}

type Shown = { path: string; query: string; onDenied: () => void }

const TABS: { name: string; permission: string; filter?: ReactNode; view: (shown: Shown) => ReactNode }[] = [
  {
    name: '호출',
    permission: 'TRIP_READ',
    view: ({ path, ...shown }) => (
      <Rows<Call> {...shown} name="호출 이력" icon="route" path={`${path}/calls`}
        columns={{
          '호출 번호': (c) => c.call_no, // 호출 상세 API가 아직 없어 연결하지 않는다
          '접수 시각': (c) => time(c.requested_at),
          상태: (c) => <Badge code={c.status} text={callStatus(c.status)} />,
          '이용 방식': (c) => label(c.mode),
          인원: (c) => `${c.headcount}명`,
          '승차 구역': (c) => c.zone_name ?? '-',
          기사: (c) => c.driver_id ?? '없음',
          운행: (c) => (c.trip_id ? tripLink(c.trip_id) : '없음'),
          재배차: (c) => (c.is_reassigned ? '있음' : '없음'),
        }} />
    ),
  },
  {
    name: '운행',
    permission: 'TRIP_READ',
    view: ({ path, ...shown }) => (
      <Rows<Trip> {...shown} name="운행 이력" icon="taxi" path={`${path}/trips`}
        columns={{
          운행번호: (t) => <a href={`#trips/${encodeURIComponent(t.trip_id)}`}>{t.trip_no}</a>,
          상태: (t) => <Badge code={t.status} />,
          차량번호: (t) => t.plate_number,
          '일행 수': (t) => `${t.party_count}팀`,
          '탑승 인원': (t) => `${t.passenger_count}명`,
          배정: (t) => time(t.assigned_at),
          '운행 시작': (t) => time(t.started_at),
          '운행 종료': (t) => time(t.ended_at),
        }} />
    ),
  },
  {
    name: '주문·결제',
    permission: 'PAYMENT_READ',
    view: ({ path, ...shown }) => (
      <Rows<Order> {...shown} name="주문 이력" icon="receipt" path={`${path}/orders`}
        columns={{
          주문: (o) => <a href={`#orders/${encodeURIComponent(o.order_id)}`}>{o.order_id}</a>,
          생성: (o) => time(o.created_at),
          '주문 상태': (o) => <Badge code={o.status} />,
          '일행 청구액': (o) => won(o.final_fare_krw),
          '일행 할인': (o) => won(o.discount_krw),
          '일행이 낸 금액': (o) => won(o.net_paid_krw),
          '일행 미납': (o) => won(o.unpaid_krw),
          '이 고객의 분담금': (o) => (o.my_share_amount_krw === null ? '없음' : won(o.my_share_amount_krw)),
        }} />
    ),
  },
  {
    name: '문의·신고',
    permission: 'CASE_READ',
    filter: (
      <label>
        관계
        <select name="relation">
          <option value="">전체</option>
          {Object.entries(RELATIONS).map(([code, name]) => <option key={code} value={code}>{name}</option>)}
        </select>
      </label>
    ),
    view: ({ path, ...shown }) => (
      <Rows<Case> {...shown} name="문의 이력" icon="chat" path={`${path}/cases`}
        columns={{
          접수번호: (c) => c.case_no,
          종류: (c) => label(c.kind),
          내용: (c) => c.summary,
          '이 고객의 관계': (c) => RELATIONS[c.relation] ?? c.relation,
          상태: (c) => <Badge code={c.status} />,
          중요도: (c) => <Badge code={c.priority} />,
          접수: (c) => time(c.created_at),
        }} />
    ),
  },
]

type Tab = (typeof TABS)[number]

function History({ tab, path, onDenied }: { tab: Tab; path: string; onDenied: () => void }) {
  const { query, turn, onSearch } = useSearch()
  return (
    <>
      {/* 공통 Filter는 from과 to를 브라우저 시간대로 바꾼다. 한국 날짜로 보내려고 다른 이름으로 받아 직접 바꾼다 */}
      <Filter onSearch={(chosen) => onSearch(koreanPeriod(chosen))}>
        {tab.filter}
        <label>시작 날짜<input type="date" name="from_day" max="9999-12-30" /></label>
        <label>끝 날짜<input type="date" name="to_day" max="9999-12-30" /></label>
      </Filter>
      <div key={turn}>{tab.view({ path, query, onDenied })}</div>
    </>
  )
}

export function CustomerDetail({ id, operator }: { id: string; operator: Operator }) {
  return (
    <>
      <Back to="#customers">고객 목록으로</Back>
      <Guarded>{(onDenied) => <DetailView key={id} id={id} operator={operator} onDenied={onDenied} />}</Guarded>
    </>
  )
}

function DetailView({ id, operator, onDenied }: { id: string; operator: Operator; onDenied: () => void }) {
  const path = customerPath(id)
  const isSame = useCallback((data: Detail) => data.customer_id === id, [id])
  const { result, retry } = useLatest<Detail>(path, onDenied, isSame)
  const [tab, setTab] = useState<Tab>() // 이력은 조회할 때마다 감사가 남으므로 고른 것만 읽는다
  const tabs = TABS.filter((t) => operator.permissions.includes(t.permission))

  if (!result) return <p aria-busy="true">불러오고 있어요</p>
  if (result.failure) return <Failed message={result.failure.message} retry={retry} />
  const data = result.data
  return (
    <>
      <h1>{data.display_name} <small>{data.customer_no}</small></h1>
      <section className="card narrow">
        <h2><Icon name="people" />고객 정보</h2>
        <Facts items={{
          휴대폰: data.phone ?? '연락처 없음',
          계정: <Badge code={data.status} />,
          가입: time(data.joined_at),
          '휴대폰 인증': verified(data.phone_verified),
          '본인 인증': verified(data.identity_verified),
          '최근 탑승한 운행': !data.last_trip_id ? '탑승한 적 없음' : operator.permissions.includes('TRIP_READ') ? tripLink(data.last_trip_id) : data.last_trip_id,
          미납액: <span className={data.unpaid_amount_krw ? 'error' : undefined}>{won(data.unpaid_amount_krw)}</span>,
          '적용 중인 제재': data.active_sanction_id ?? '없음',
        }} />
      </section>
      {tabs.length > 0 && (
        <section className="card">
          <h2><Icon name="history" />이력</h2>
          <div className="tabs">
            {tabs.map((t) => <button key={t.name} className="tab" aria-pressed={t === tab} onClick={() => setTab(t)}>{t.name}</button>)}
          </div>
          {tab ? <History key={tab.name} tab={tab} path={path} onDenied={onDenied} /> : <p className="sub">볼 이력을 골라 주세요.</p>}
        </section>
      )}
    </>
  )
}
