import { useSearch } from '../api/useSearch.ts'
import { Filter, List } from '../components.tsx'
import { label, time } from '../labels.ts'

type Task = {
  task_id: string; payment_id: string; kind: string; amount_krw: number | null; status: string; requested_by_type: string
  operator_id: string | null; queued_at: string; completed_at: string | null; fail_reason: string | null
}
const KINDS = ['REFUND', 'RECHECK', 'DUPLICATE_CORRECTION', 'CARD_CHANGE']
const STATUSES = ['QUEUED', 'PROCESSING', 'CHECKING', 'SUCCEEDED', 'FAILED']

function Choice({ name, title, codes }: { name: string; title: string; codes: string[] }) {
  return (
    <label>
      {title}
      <select name={name}>
        <option value="">전체</option>
        {codes.map((code) => <option key={code} value={code}>{label(code)}</option>)}
      </select>
    </label>
  )
}

export default function PaymentTasks() {
  const { query, turn, onSearch } = useSearch()
  return (
    <>
      <h1>환불·재확인</h1>
      <p className="sub">환불과 결제 재확인 작업이 어디까지 됐는지 봅니다.</p>
      <section className="card">
        <Filter onSearch={onSearch}>
          <Choice name="kind" title="종류" codes={KINDS} />
          <Choice name="status" title="상태" codes={STATUSES} />
          <label>작업·결제 ID<input name="keyword" maxLength={50} /></label>
        </Filter>
        <List<Task>
          key={turn}
          path="/payment-tasks"
          query={query}
          columns={{
            접수: (t) => time(t.queued_at),
            '작업 ID': (t) => t.task_id,
            '결제 ID': (t) => t.payment_id,
            종류: (t) => label(t.kind),
            금액: (t) => (t.amount_krw === null ? '-' : `${t.amount_krw.toLocaleString('ko-KR')}원`),
            상태: (t) => label(t.status),
            '요청한 쪽': (t) => (t.operator_id ? `운영자 ${t.operator_id}` : label(t.requested_by_type)),
            완료: (t) => time(t.completed_at),
            '실패 이유': (t) => t.fail_reason ?? '-',
          }}
        />
      </section>
    </>
  )
}
