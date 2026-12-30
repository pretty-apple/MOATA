import { useState, type FormEvent, type ReactNode } from 'react'
import { useFetch } from './api/useFetch.ts'
import { label } from './labels.ts'

type Page<T> = { items: T[]; page?: number; size?: number; total_count?: number }

export function Failed({ message, retry }: { message: string; retry: () => void }) {
  return (
    <div className="failed">
      <p role="alert" className="error">{message}</p>
      <button onClick={retry}>다시 시도</button>
    </div>
  )
}

export function List<T>({ path, query = '', columns }: { path: string; query?: string; columns: Record<string, (item: T) => ReactNode> }) {
  const [page, setPage] = useState(1)
  const { data: fresh, error, retry, last: previous } = useFetch<Page<T>>(`${path}?${query}&page=${page}`)

  if (error) return <Failed message={error} retry={retry} />
  const data = fresh ?? previous
  if (!data) return <p aria-busy="true">불러오고 있어요</p>
  const last = data.size && data.total_count != null ? Math.max(1, Math.ceil(data.total_count / data.size)) : 1
  return (
    <div aria-busy={!fresh}>
      <p className="sub" role="status">{data.total_count == null ? '조회된 항목' : '모두'} {(data.total_count ?? data.items.length).toLocaleString('ko-KR')}건</p>
      {data.items.length > 0 && (
        <div className="scroll" tabIndex={0} role="region" aria-label="목록">
          <table>
            <thead><tr>{Object.keys(columns).map((name) => <th key={name} scope="col">{name}</th>)}</tr></thead>
            <tbody>{data.items.map((item, i) => <tr key={i}>{Object.entries(columns).map(([name, cell]) => <td key={name}>{cell(item)}</td>)}</tr>)}</tbody>
          </table>
        </div>
      )}
      {(last > 1 || page > 1) && (
        <div className="pages">
          <button className="soft" disabled={page === 1} onClick={() => setPage(page - 1)}>이전</button>
          <span>{page} / {last}</span>
          <button className="soft" disabled={page >= last} onClick={() => setPage(page + 1)}>다음</button>
        </div>
      )}
    </div>
  )
}

export function Filter({ onSearch, children }: { onSearch: (query: string) => void; children: ReactNode }) {
  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const query = new URLSearchParams()
    for (const [name, value] of new FormData(e.currentTarget)) {
      if (typeof value !== 'string' || !value.trim()) continue
      const day = new Date(`${value}T00:00`)
      if (name === 'to') day.setDate(day.getDate() + 1)
      query.set(name, name === 'from' || name === 'to' ? day.toISOString() : name === 'at' ? new Date(value).toISOString() : value.trim())
    }
    onSearch(query.toString())
  }
  return (
    <form className="filter" onSubmit={submit}>
      {children}
      <button>조회</button>
    </form>
  )
}

export function Period() {
  return (
    <>
      <label>시작 날짜<input type="date" name="from" max="9999-12-30" /></label>
      <label>끝 날짜<input type="date" name="to" max="9999-12-30" /></label>
    </>
  )
}

export function Facts({ items }: { items: Record<string, ReactNode> }) {
  return <dl>{Object.entries(items).map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value ?? '-'}</dd></div>)}</dl>
}

export function Choice({ name, title, codes }: { name: string; title: string; codes: string[] }) {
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

/** 쪽을 나누지 않는 표 */
export function Table<T>({ name, items, columns }: { name: string; items: T[]; columns: Record<string, (item: T) => ReactNode> }) {
  if (items.length === 0) return <p className="sub">없습니다.</p>
  return (
    <div className="scroll" tabIndex={0} role="region" aria-label={name}>
      <table>
        <thead><tr>{Object.keys(columns).map((title) => <th key={title} scope="col">{title}</th>)}</tr></thead>
        <tbody>{items.map((item, i) => <tr key={i}>{Object.entries(columns).map(([title, cell]) => <td key={title}>{cell(item)}</td>)}</tr>)}</tbody>
      </table>
    </div>
  )
}
