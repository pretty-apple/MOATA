import { useFetch } from '../api/useFetch.ts'
import { useSearch } from '../api/useSearch.ts'
import { Back, Badge, Facts, Failed, Filter, Icon, List, Period } from '../components.tsx'
import { label, time } from '../labels.ts'

type Log = { audit_id: string; operator_id: string | null; action: string; target_type: string; target_id: string; result: string; created_at: string }
type Detail = Log & { reason: string | null; before: object | null; after: object | null }

const values = (data: object | null) => data && <pre>{JSON.stringify(data, null, 2)}</pre>

export function AuditLogs() {
  const { query, turn, onSearch } = useSearch()
  return (
    <>
      <h1>작업 이력</h1>
      <p className="sub">운영자의 로그인, 조회, 변경, 접근 거부 기록을 확인합니다.</p>
      <Filter onSearch={onSearch}>
        <label>
          종류
          <select name="action_group">
            <option value="">전체</option>
            <option value="LOGIN">로그인</option>
            <option value="CHANGE">변경</option>
            <option value="DENIED">접근 거부</option>
          </select>
        </label>
        <label>운영자 ID<input name="operator_id" maxLength={50} /></label>
        <label>대상 ID<input name="target_id" maxLength={200} /></label>
        <Period />
      </Filter>
      <section className="card">
        <List<Log>
          key={turn}
          path="/audit-logs"
          title="접속 및 업무 이력"
          icon="history"
          query={query}
          columns={{
            시각: (a) => <a href={`#audit/${a.audit_id}`}>{time(a.created_at)}</a>,
            '운영자 ID': (a) => a.operator_id ?? '-',
            작업: (a) => label(a.action),
            대상: (a) => label(a.target_type),
            '대상 ID': (a) => a.target_id,
            결과: (a) => <Badge code={a.result} />,
          }}
        />
      </section>
    </>
  )
}

export function AuditLog({ id }: { id: string }) {
  const { data, error, retry } = useFetch<Detail>(`/audit-logs/${encodeURIComponent(id)}`)
  return (
    <>
      <Back to="#audit">작업 이력으로</Back>
      <h1>작업 상세</h1>
      {error ? <Failed message={error} retry={retry} /> : !data ? <p aria-busy="true">불러오고 있어요</p> : (
        <section className="card narrow">
          <h2><Icon name="history" />{label(data.action)} <Badge code={data.result} /></h2>
          <Facts items={{
            시각: time(data.created_at),
            '운영자 ID': data.operator_id,
            대상: label(data.target_type),
            '대상 ID': data.target_id,
            사유: label(data.reason),
            '바꾸기 전': values(data.before),
            '바꾼 뒤': values(data.after),
          }} />
        </section>
      )}
    </>
  )
}
