import { useCallback, useEffect, useState } from 'react'
import { ApiError, clearToken, hasToken, request, type Operator } from './api/client.ts'
import Account from './pages/Account.tsx'
import Login from './pages/Login.tsx'

const ROLES = { CUSTOMER_SUPPORT: '고객 지원', DRIVER_REVIEWER: '기사 심사', ADMIN: '관리자' }
const EXPIRED = '로그인이 끝났습니다. 다시 로그인해 주세요.'

export default function App() {
  const [operator, setOperator] = useState<Operator | null>(null)
  const [loading, setLoading] = useState(hasToken)
  const [error, setError] = useState('') // 로그인했는데 서버에 닿지 않을 때
  const [notice, setNotice] = useState('') // 로그인 화면에 보일 안내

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

  // 새로 고침해도 로그인을 이어 간다
  useEffect(() => {
    if (hasToken()) void load()
  }, [load])

  // 서버의 로그인이 끝나는 시각에 화면도 닫는다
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

  return (
    <div className="console">
      <aside>
        <p className="brand">모아타</p>
        <nav aria-label="운영 메뉴">
          <a href="#account" aria-current="page">운영자 권한</a>
        </nav>
        <div className="me">
          <strong>{operator.display_name}</strong>
          <span>{ROLES[operator.role]}</span>
          <button className="soft" onClick={() => void logOut()}>로그아웃</button>
        </div>
      </aside>
      <main>
        {error && <p role="alert" className="error">{error}</p>}
        <Account operator={operator} />
      </main>
    </div>
  )
}
