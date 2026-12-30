import { useState, type CSSProperties, type FormEvent, type ReactNode } from 'react'
import { useFetch } from './api/useFetch.ts'
import { label, tone, type Tone } from './labels.ts'

type Page<T> = { items: T[]; page?: number; size?: number; total_count?: number }

const ICONS = import.meta.glob<string>('./assets/icon/*.svg', { eager: true, query: '?url', import: 'default' })

export function Icon({ name, className = '' }: { name: string; className?: string }) {
  return <span className={`icon ${className}`} style={{ '--icon': `url("${ICONS[`./assets/icon/${name}.svg`]}")` } as CSSProperties} aria-hidden="true" />
}

export function Badge({ code, text = label(code), look = tone(code) }: { code: string | null; text?: string; look?: Tone }) {
  return <span className={`badge ${look}`}>{text}</span>
}

export function Back({ to, children }: { to: string; children: ReactNode }) {
  return <a className="back" href={to}><Icon name="next" />{children}</a>
}

export function Title({ icon, title, children }: { icon: string; title: ReactNode; children?: ReactNode }) {
  return <div className="title"><h2><Icon name={icon} />{title}</h2>{children}</div>
}

export function Failed({ message, retry }: { message: string; retry: () => void }) {
  return (
    <div className="failed">
      <p role="alert" className="error">{message}</p>
      <button onClick={retry}>다시 시도</button>
    </div>
  )
}

export type Moment = { at: ReactNode; title: ReactNode; sub?: ReactNode; look?: Tone }

export function Timeline({ items }: { items: Moment[] }) {
  return (
    <ol className="timeline">
      {items.map(({ at, title, sub, look = 'primary' }, i) => (
        <li key={i} className={look}><span className="at">{at}</span><div><strong>{title}</strong>{sub && <span className="sub">{sub}</span>}</div></li>
      ))}
    </ol>
  )
}

type Rows<T> = { columns: Record<string, (item: T) => ReactNode>; moment?: undefined } | { columns?: undefined; moment: (item: T) => Moment }

export function List<T>({ path, query = '', title, icon, columns, moment }: { path: string; query?: string; title: string; icon: string } & Rows<T>) {
  const [page, setPage] = useState(1)
  const { data: fresh, error, retry, last: previous } = useFetch<Page<T>>(`${path}?${query}&page=${page}`)
  const data = error ? undefined : fresh ?? previous
  return (
    <div aria-busy={!fresh && !error}>
      <Title icon={icon} title={title}>
        {data && <p role="status">{data.total_count == null ? '조회된 항목' : '모두'} {(data.total_count ?? data.items.length).toLocaleString('ko-KR')}건</p>}
      </Title>
      {error ? <Failed message={error} retry={retry} /> : !data ? <p aria-busy="true">불러오고 있어요</p> : (
        <>
          {columns || data.items.length === 0 ? <Table name={title} icon={icon} items={data.items} columns={columns ?? {}} /> : <Timeline items={data.items.map(moment!)} />}
          <Pages page={page} last={data.size && data.total_count != null ? Math.ceil(data.total_count / data.size) : 1} onMove={setPage} />
        </>
      )}
    </div>
  )
}

export function Pages({ page, last, onMove }: { page: number; last: number; onMove: (page: number) => void }) {
  if (last <= 1 && page === 1) return null
  return (
    <div className="pages">
      <button className="soft" disabled={page === 1} onClick={() => onMove(page - 1)}>이전</button>
      <span>{page} / {Math.max(1, last)}</span>
      <button className="soft" disabled={page >= last} onClick={() => onMove(page + 1)}>다음</button>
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
      <button><Icon name="search" />조회</button>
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
export function Table<T>({ name, icon, items, columns }: { name: string; icon?: string; items: T[]; columns: Record<string, (item: T) => ReactNode> }) {
  if (items.length === 0) return <p className="sub">없습니다.</p>
  return (
    <div className="scroll" tabIndex={0} role="region" aria-label={name}>
      <table>
        <thead><tr>{Object.keys(columns).map((title) => <th key={title} scope="col">{title}</th>)}</tr></thead>
        <tbody>{items.map((item, i) => <tr key={i}>{Object.entries(columns).map(([title, cell], n) => <td key={title} className={n ? undefined : 'first'}>{!n && icon && <Icon name={icon} />}{cell(item)}</td>)}</tr>)}</tbody>
      </table>
    </div>
  )
}
