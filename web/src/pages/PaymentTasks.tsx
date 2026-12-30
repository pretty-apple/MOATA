import { useState } from 'react'
import { useSearch } from '../api/useSearch.ts'
import { Badge, Choice, Filter, List } from '../components.tsx'
import { label, time, won } from '../labels.ts'

export type Task = {
  task_id: string; payment_id: string; kind: string; amount_krw: number | null; status: string; requested_by_type: string
  operator_id: string | null; queued_at: string; completed_at: string | null; fail_reason: string | null
}
type Refund = {
  refund_id: string; payment_id: string; kind: string; amount_krw: number; reason: string; status: string
  operator_id: string | null; requested_at: string; processed_at: string | null; fail_reason: string | null
}
const KINDS = ['REFUND', 'RECHECK', 'DUPLICATE_CORRECTION', 'CARD_CHANGE']
const STATUSES = ['QUEUED', 'PROCESSING', 'CHECKING', 'SUCCEEDED', 'FAILED']
const REFUNDS = ['REQUESTED', 'REVIEWING', 'PROCESSING', 'REFUNDED', 'REJECTED', 'FAILED']

const compare = (item: { payment_id: string }) => <a href={`#refund/${item.payment_id}`}>{item.payment_id}</a>

function RefundList() {
  const { query, turn, onSearch } = useSearch()
  return (
    <>
      <Filter onSearch={onSearch}>
        <Choice name="status" title="상태" codes={REFUNDS} />
        <label>환불·결제 ID<input name="keyword" maxLength={50} /></label>
      </Filter>
      <section className="card">
        <List<Refund>
          key={turn}
          path="/refunds"
          title="환불 요청"
          icon="receipt"
          query={query}
          columns={{
            접수: (r) => time(r.requested_at),
            '환불 ID': (r) => r.refund_id,
            '결제 ID': compare,
            종류: (r) => label(r.kind),
            금액: (r) => won(r.amount_krw),
            상태: (r) => <Badge code={r.status} />,
            사유: (r) => r.reason,
            완료: (r) => time(r.processed_at),
            '실패 이유': (r) => r.fail_reason ?? '-',
          }}
        />
      </section>
    </>
  )
}

function TaskList() {
  const { query, turn, onSearch } = useSearch()
  return (
    <>
      <Filter onSearch={onSearch}>
        <Choice name="kind" title="종류" codes={KINDS} />
        <Choice name="status" title="상태" codes={STATUSES} />
        <label>작업·결제 ID<input name="keyword" maxLength={50} /></label>
      </Filter>
      <section className="card">
        <List<Task>
          key={turn}
          path="/payment-tasks"
          title="모든 작업"
          icon="swap"
          query={query}
          columns={{
            접수: (t) => time(t.queued_at),
            '작업 ID': (t) => <a href={`#tasks/${t.task_id}`}>{t.task_id}</a>,
            '결제 ID': compare,
            종류: (t) => label(t.kind),
            금액: (t) => won(t.amount_krw),
            상태: (t) => <Badge code={t.status} />,
            '요청한 쪽': (t) => (t.operator_id ? `운영자 ${t.operator_id}` : label(t.requested_by_type)),
            완료: (t) => time(t.completed_at),
            '실패 이유': (t) => t.fail_reason ?? '-',
          }}
        />
      </section>
    </>
  )
}

export default function PaymentTasks() {
  const [tab, setTab] = useState<'refunds' | 'tasks'>('refunds')
  return (
    <>
      <h1>환불 관리</h1>
      <p className="sub">결제 ID를 누르면 같은 분담금의 승인을 대조하고 환불할 수 있습니다.</p>
      <div className="tabs" role="group" aria-label="보기">
        <button className="tab" aria-pressed={tab === 'refunds'} onClick={() => setTab('refunds')}>환불 목록</button>
        <button className="tab" aria-pressed={tab === 'tasks'} onClick={() => setTab('tasks')}>재확인·중복 결제 등 모든 작업</button>
      </div>
      {tab === 'refunds' ? <RefundList /> : <TaskList />}
    </>
  )
}
