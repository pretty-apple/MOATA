import { Fragment, useCallback, useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import Brand from './Brand.tsx'
import { ApiError, clearToken, getToken, hasToken, request, type Operator } from './api/client.ts'
import { Failed, Icon } from './components.tsx'
import Account from './pages/Account.tsx'
import { ApplicationDetail, ApplicationList } from './pages/Applications.tsx'
import { AuditLog, AuditLogs } from './pages/Audit.tsx'
import { CallDetail, Calls } from './pages/Calls.tsx'
import Cases from './pages/Cases.tsx'
import { CustomerDetail, Customers } from './pages/Customers.tsx'
import { DriverDetail, Drivers } from './pages/Drivers.tsx'
import Login from './pages/Login.tsx'
import { LostItemMatch, LostItems } from './pages/LostItems.tsx'
import Moderation from './pages/Moderation.tsx'
import PaymentTask from './pages/PaymentTask.tsx'
import PaymentTasks from './pages/PaymentTasks.tsx'
import { Order, Orders } from './pages/Orders.tsx'
import Policy, { PolicyVersion } from './pages/Policy.tsx'
import { PoolDetail, Pools } from './pages/Pools.tsx'
import Refund from './pages/Refund.tsx'
import Transaction from './pages/Transaction.tsx'
import Trip from './pages/Trip.tsx'
import Trips from './pages/Trips.tsx'
import Zones from './pages/Zones.tsx'

const ROLES = { CUSTOMER_SUPPORT: '고객 지원', DRIVER_REVIEWER: '기사 심사', ADMIN: '관리자' }
const EXPIRED = '로그인이 끝났습니다. 다시 로그인해 주세요.'

type Menu = { hash: string; name: string; group: number; icon: string; permission?: string; hidden?: boolean; view: (id: string | undefined, operator: Operator) => ReactNode }

const MENUS: Menu[] = [
  { hash: 'applications', name: '기사·차량 심사', group: 1, icon: 'shield', permission: 'DRIVER_REVIEW', view: (id) => (id ? <ApplicationDetail id={id} /> : <ApplicationList />) },
  { hash: 'drivers', name: '기사·차량', group: 1, icon: 'taxi', permission: 'DRIVER_READ', view: (id, operator) => (id ? <DriverDetail id={id} operator={operator} /> : <Drivers />) },
  { hash: 'customers', name: '고객', group: 1, icon: 'people', permission: 'CUSTOMER_READ', view: (id, operator) => (id ? <CustomerDetail id={id} operator={operator} /> : <Customers />) },
  { hash: 'calls', name: '호출·배정', group: 2, icon: 'route', permission: 'TRIP_READ', view: (id) => (id ? <CallDetail id={id} /> : <Calls />) },
  { hash: 'trips', name: '운행 이력', group: 2, icon: 'history', permission: 'TRIP_READ', view: (id, operator) => (id ? <Trip id={id} operator={operator} /> : <Trips operator={operator} />) },
  { hash: 'pools', name: '합승 이력', group: 2, icon: 'share', permission: 'TRIP_READ', view: (id, operator) => (id ? <PoolDetail id={id} operator={operator} /> : <Pools operator={operator} />) },
  { hash: 'zones', name: '운영 현황', group: 2, icon: 'grid', permission: 'TRIP_READ', view: () => <Zones /> },
  { hash: 'cases', name: '문의', group: 3, icon: 'chat', permission: 'CASE_READ', view: (id) => <Cases id={id} /> },
  { hash: 'lost-items', name: '분실물', group: 3, icon: 'lost', permission: 'CASE_READ', view: (id, operator) => (id ? <LostItemMatch tripId={id} /> : <LostItems operator={operator} />) },
  { hash: 'moderation', name: '이상 징후·제재', group: 3, icon: 'warn', permission: 'SANCTION_READ', view: (id, operator) => <Moderation id={id} operator={operator} /> },
  { hash: 'orders', name: '주문·결제', group: 4, icon: 'receipt', permission: 'PAYMENT_READ', view: (id, operator) => (id ? <Order id={id} operator={operator} /> : <Orders />) },
  { hash: 'payments', name: '환불 관리', group: 4, icon: 'card', permission: 'PAYMENT_READ', view: () => <PaymentTasks /> },
  { hash: 'tasks', name: '환불·재확인 결과', group: 4, icon: 'card', permission: 'PAYMENT_READ', hidden: true, view: (id) => id && <PaymentTask id={id} /> },
  { hash: 'refund', name: '환불 요청', group: 4, icon: 'swap', permission: 'PAYMENT_READ', view: (id, operator) => <Refund id={id} operator={operator} /> },
  { hash: 'policies', name: '운영 정책', group: 4, icon: 'sliders', permission: 'PAYMENT_READ', view: (id) => <Policy id={id} /> },
  { hash: 'fare-policies', name: '정책 상세', group: 4, icon: 'sliders', permission: 'PAYMENT_READ', hidden: true, view: (id) => id && <PolicyVersion id={id} /> },
  { hash: 'transactions', name: '결제사 거래', group: 4, icon: 'card', permission: 'PAYMENT_READ', hidden: true, view: (id) => id && <Transaction id={id} /> },
  { hash: 'audit', name: '작업 이력', group: 5, icon: 'clock', permission: 'AUDIT_READ', view: (id) => (id ? <AuditLog id={id} /> : <AuditLogs />) },
  { hash: 'account', name: '운영자 권한', group: 5, icon: 'lock', view: (_, operator) => <Account operator={operator} /> },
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
  const [denied, setDenied] = useState('')
  const hash = useSyncExternalStore(subscribe, () => window.location.hash)
  const main = useRef<HTMLElement>(null)
  const [name, id] = hash.slice(1).split('/')
  const menus = MENUS.filter((m) => !m.permission || operator?.permissions.includes(m.permission))
  const menu = menus.find((m) => m.hash === name && (id || !m.hidden)) ?? menus.find((m) => m.hash === 'account')!
  const title = operator ? `${menu.name} - 모아타 관리자` : '모아타 관리자'

  const leave = useCallback((message: string) => {
    clearToken()
    setOperator(null)
    setLoading(false)
    setError('')
    setDenied('')
    setNotice(message)
  }, [])

  const load = useCallback(
    () => {
      const token = getToken()
      const ifSame = <T,>(apply: (value: T) => void) => (value: T) => {
        if (token === getToken()) apply(value) // 기다리는 사이 만료되거나 다른 세션이 됐으면 버린다
      }
      return request<Operator>('GET', '/auth/me')
        .then(
          ifSame((next) => {
            if (new Date(next.expires_at).getTime() <= Date.now()) return leave(EXPIRED)
            setOperator(next)
            setDenied('')
          }),
          ifSame((e) => {
            if (e instanceof ApiError && (e.status === 401 || e.status === 403)) leave(EXPIRED)
            else setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')
          }),
        )
        .finally(() => setLoading(false))
    },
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
  // 호출 조회가 한 번이라도 거부되면 열린 상세를 모두 닫고, 권한을 다시 확인할 때까지 조회하지 않는다
  useEffect(() => {
    const deny = (lost: string, message: string) => () => {
      setDenied(message)
      setOperator((now) => now && { ...now, permissions: now.permissions.filter((permission) => permission !== lost) })
    }
    const denyCalls = deny('TRIP_READ', '호출과 운행을 볼 권한이 없습니다.')
    const denyLostItems = deny('CASE_READ', '분실물을 볼 권한이 없습니다.')
    window.addEventListener('moata-calls-denied', denyCalls)
    window.addEventListener('moata-lost-items-denied', denyLostItems)
    return () => {
      window.removeEventListener('moata-calls-denied', denyCalls)
      window.removeEventListener('moata-lost-items-denied', denyLostItems)
    }
  }, [])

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
      <header className="top">
        <Brand />
        <p className="crumbs"><Icon name="grid" />운영 콘솔<Icon name="next" /><strong>{menu.name}</strong></p>
      </header>
      <aside>
        <p className="menu-title" aria-hidden="true">운영 메뉴</p>
        <nav aria-label="운영 메뉴">
          {menus.filter((m) => !m.hidden).map((m, i, shown) => (
            <Fragment key={m.hash}>
              {i > 0 && shown[i - 1].group !== m.group && <hr />}
              <a href={`#${m.hash}`} aria-current={m === menu ? 'page' : undefined}><Icon name={m.icon} />{m.name}{m === menu && <Icon name="next" className="next" />}</a>
            </Fragment>
          ))}
        </nav>
        <div className="me">
          <span className="face" aria-hidden="true">{operator.display_name.slice(0, 1)}</span>
          <strong>{operator.display_name}</strong>
          <span>{ROLES[operator.role]}</span>
          <button className="soft" onClick={() => void logOut()}>로그아웃</button>
        </div>
      </aside>
      <main ref={main} tabIndex={-1}>
        {error && <p role="alert" className="error">{error}</p>}
        {denied && <Failed message={denied} retry={retry} />}
        {/* 문의는 목록과 상세를 오갈 때 화면을 스스로 나누고 로그인을 다시 확인한다 */}
        <div key={menu.hash === 'cases' ? 'cases' : `${menu.hash}/${id}`}>{menu.view(id, operator)}</div>
      </main>
    </div>
  )
}
