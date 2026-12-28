import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import { ApiError, clearToken, hasToken, request, type Operator } from './api/client.ts'
import Account from './pages/Account.tsx'
import { ApplicationDetail, ApplicationList } from './pages/Applications.tsx'
import { AuditLog, AuditLogs } from './pages/Audit.tsx'
import Cases from './pages/Cases.tsx'
import { DriverDetail, Drivers } from './pages/Drivers.tsx'
import Login from './pages/Login.tsx'
import PaymentTask from './pages/PaymentTask.tsx'
import PaymentTasks from './pages/PaymentTasks.tsx'
import { Order, Orders } from './pages/Orders.tsx'
import Policy from './pages/Policy.tsx'
import Refund from './pages/Refund.tsx'
import Trip from './pages/Trip.tsx'
import Zones from './pages/Zones.tsx'

const ROLES = { CUSTOMER_SUPPORT: '고객 지원', DRIVER_REVIEWER: '기사 심사', ADMIN: '관리자' }
const EXPIRED = '로그인이 끝났습니다. 다시 로그인해 주세요.'

type Menu = { hash: string; name: string; permission?: string; hidden?: boolean; view: (id: string | undefined, operator: Operator) => ReactNode }

const MENUS: Menu[] = [
  { hash: 'applications', name: '기사·차량 심사', permission: 'DRIVER_REVIEW', view: (id) => (id ? <ApplicationDetail id={id} /> : <ApplicationList />) },
  { hash: 'drivers', name: '기사·차량', permission: 'DRIVER_READ', view: (id, operator) => (id ? <DriverDetail id={id} operator={operator} /> : <Drivers />) },
  { hash: 'trips', name: '운행', permission: 'TRIP_READ', hidden: true, view: (id, operator) => id && <Trip id={id} operator={operator} /> },
  { hash: 'zones', name: '운영 현황', permission: 'TRIP_READ', view: () => <Zones /> },
  { hash: 'cases', name: '문의', permission: 'CASE_READ', view: (id) => <Cases id={id} /> },
  { hash: 'orders', name: '주문·결제', permission: 'PAYMENT_READ', view: (id, operator) => (id ? <Order id={id} operator={operator} /> : <Orders />) },
  { hash: 'payments', name: '환불 관리', permission: 'PAYMENT_READ', view: () => <PaymentTasks /> },
  { hash: 'tasks', name: '환불·재확인 결과', permission: 'PAYMENT_READ', hidden: true, view: (id) => id && <PaymentTask id={id} /> },
  { hash: 'refund', name: '환불 요청', permission: 'PAYMENT_READ', view: (id, operator) => <Refund id={id} operator={operator} /> },
  { hash: 'policies', name: '운영 정책', permission: 'PAYMENT_READ', view: (id) => <Policy id={id} /> },
  { hash: 'audit', name: '작업 이력', permission: 'AUDIT_READ', view: (id) => (id ? <AuditLog id={id} /> : <AuditLogs />) },
  { hash: 'account', name: '운영자 권한', view: (_, operator) => <Account operator={operator} /> },
]

function subscribe(changed: () => void) {
  window.addEventListener('hashchange', changed)
  return () => window.removeEventListener('hashchange', changed)
}

export default function App() {
  const [operator, setOperator] = useState<Operator | null>(null)
  const [loading, setLoading] = useState(hasToken)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const hash = useSyncExternalStore(subscribe, () => window.location.hash)
  const main = useRef<HTMLElement>(null)
  const [name, id] = hash.slice(1).split('/')
  const menus = MENUS.filter((m) => !m.permission || operator?.permissions.includes(m.permission))
  const menu = menus.find((m) => m.hash === name && (id || !m.hidden)) ?? menus.find((m) => m.hash === 'account')!
  const title = operator ? `${menu.name} - 모아타 관리자` : '모아타 관리자'

  const leave = useCallback((message: string) => {
    clearToken()
    setOperator(null)
    setError('')
    setNotice(message)
  }, [])

  const load = useCallback(
    () =>
      request<Operator>('GET', '/auth/me')
        .then(setOperator, (e) => {
          if (e instanceof ApiError && (e.status === 401 || e.status === 403)) leave(EXPIRED)
          else setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')
        })
        .finally(() => setLoading(false)),
    [leave],
  )

  function retry() {
    setLoading(true)
    setError('')
    void load()
  }

  useEffect(() => {
    if (hasToken()) void load()
  }, [load])

  useEffect(() => {
    if (!operator) return
    const timer = setTimeout(() => leave(EXPIRED), new Date(operator.expires_at).getTime() - Date.now())
    return () => clearTimeout(timer)
  }, [operator, leave])

  useEffect(() => {
    const expired = () => leave(EXPIRED)
    window.addEventListener('moata-expired', expired)
    return () => window.removeEventListener('moata-expired', expired)
  }, [leave])

  useEffect(() => {
    document.title = title
  }, [title])

  useEffect(() => {
    main.current?.focus({ preventScroll: true })
  }, [hash])

  async function logOut() {
    setError('')
    try {
      await request('DELETE', '/auth/sessions/current')
      leave('')
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) leave('')
      else setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')
    }
  }

  if (loading) return <main className="login" aria-busy="true">불러오고 있어요</main>
  if (!operator && error)
    return (
      <main className="login">
        <div className="card">
          <p role="alert" className="error">{error}</p>
          <button onClick={retry}>다시 시도</button>
        </div>
      </main>
    )
  if (!operator) return <Login key={notice} notice={notice} onLogin={(next) => { setNotice(''); setOperator(next) }} />

  return (
    <div className="console">
      <aside>
        <p className="brand">모아타</p>
        <nav aria-label="운영 메뉴">
          {menus.filter((m) => !m.hidden).map((m) => <a key={m.hash} href={`#${m.hash}`} aria-current={m === menu ? 'page' : undefined}>{m.name}</a>)}
        </nav>
        <div className="me">
          <strong>{operator.display_name}</strong>
          <span>{ROLES[operator.role]}</span>
          <button className="soft" onClick={() => void logOut()}>로그아웃</button>
        </div>
      </aside>
      <main ref={main} tabIndex={-1}>
        {error && <p role="alert" className="error">{error}</p>}
        {/* 문의는 목록과 상세를 오갈 때 화면을 스스로 나누고 로그인을 다시 확인한다 */}
        <div key={menu.hash === 'cases' ? 'cases' : `${menu.hash}/${id}`}>{menu.view(id, operator)}</div>
      </main>
    </div>
  )
}
