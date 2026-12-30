import { useState, type FormEvent } from 'react'
import Brand from '../Brand.tsx'
import { Icon } from '../components.tsx'
import { ApiError, logIn, type Operator } from '../api/client.ts'

export default function Login({ notice, onLogin }: { notice: string; onLogin: (operator: Operator) => void }) {
  const [error, setError] = useState(notice)
  const [busy, setBusy] = useState(false)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const form = new FormData(event.currentTarget)
    setBusy(true)
    setError('')
    try {
      onLogin(await logIn(String(form.get('account')).trim(), String(form.get('password'))))
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')
      setBusy(false)
    }
  }

  return (
    <main className="login">
      <form className="card" onSubmit={submit}>
        <Brand />
        <h1>운영자 로그인</h1>
        <label>
          사내 계정
          <span className="field"><Icon name="people" /><input name="account" autoComplete="username" maxLength={50} required autoFocus /></span>
        </label>
        <label>
          비밀번호
          <span className="field"><Icon name="lock" /><input name="password" type="password" autoComplete="current-password" maxLength={64} required /></span>
        </label>
        {error && <p role="alert" className="error">{error}</p>}
        <button disabled={busy}>{busy ? '확인하고 있어요' : <><Icon name="shield" />운영 콘솔 로그인</>}</button>
      </form>
    </main>
  )
}
