import { useCallback, useEffect, useState, useSyncExternalStore } from 'react'
import { ApiError, clearToken, hasToken, request, type Operator } from './api/client.ts'
import Account from './pages/Account.tsx'
import { ApplicationDetail, ApplicationList } from './pages/Applications.tsx'
import Login from './pages/Login.tsx'

const ROLES = { CUSTOMER_SUPPORT: '고객 지원', DRIVER_REVIEWER: '기사 심사', ADMIN: '관리자' }
const EXPIRED = '로그인이 끝났습니다. 다시 로그인해 주세요.'

function onHashChange(notify: () => void) {
  addEventListener('hashchange', notify)
  return () => removeEventListener('hashchange', notify)
}

export default function App() {
  const [section, id] = useSyncExternalStore(onHashChange, () => location.hash).slice(1).split('/')
  const [operator, setOperator] = useState<Operator | null>(null)
  const [loading, setLoading] = useState(hasToken)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  const leave = useCallback((message: string) => {
    clearToken()
    setOperator(null)
    setError('')
    setNotice(message)
  }, [])

  const expire = useCallback(() => leave(EXPIRED), [leave])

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

  const reviewing = section === 'applications' && operator.permissions.includes('DRIVER_REVIEW')

  return (
    <div className="console">
      <aside>
        <p className="brand">모아타</p>
        <nav aria-label="운영 메뉴">
          {operator.permissions.includes('DRIVER_REVIEW') && <a href="#applications" aria-current={reviewing ? 'page' : undefined}>기사·차량 심사</a>}
          <a href="#account" aria-current={reviewing ? undefined : 'page'}>운영자 권한</a>
        </nav>
        <div className="me">
          <strong>{operator.display_name}</strong>
          <span>{ROLES[operator.role]}</span>
          <button className="soft" onClick={() => void logOut()}>로그아웃</button>
        </div>
      </aside>
      <main>
        {error && <p role="alert" className="error">{error}</p>}
        {!reviewing ? <Account operator={operator} />
          : id ? <ApplicationDetail key={id} id={id} onExpired={expire} />
          : <ApplicationList onExpired={expire} />}
      </main>
    </div>
  )
}
