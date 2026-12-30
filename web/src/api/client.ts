export type Operator = { operator_id: string; display_name: string; role: 'CUSTOMER_SUPPORT' | 'DRIVER_REVIEWER' | 'ADMIN'; permissions: string[]; expires_at: string }

const KEY = 'moata-admin-token'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export const getToken = () => sessionStorage.getItem(KEY)
export const hasToken = () => getToken() !== null
export const clearToken = () => sessionStorage.removeItem(KEY)

const CALLS = /^\/(calls\b|trips\/[^/]+\/events\b)/

export async function request<T>(method: 'GET' | 'POST' | 'DELETE', path: string, body?: unknown, idempotencyKey?: string): Promise<T> {
  const token = sessionStorage.getItem(KEY)
  let response: Response
  try {
    response = await fetch(`/api/v1/admin${path}`, {
      method,
      headers: { ...(token && { Authorization: `Bearer ${token}` }), ...(body !== undefined && { 'Content-Type': 'application/json' }), ...(idempotencyKey && { 'Idempotency-Key': idempotencyKey }) },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(15_000),
    })
  } catch {
    throw new ApiError(0, '인터넷 연결을 확인하고 다시 시도해 주세요.')
  }
  const envelope = await response.json().catch(() => null)
  if (token && token === sessionStorage.getItem(KEY)) {
    if (response.status === 401) window.dispatchEvent(new Event('moata-expired'))
    if (response.status === 403 && CALLS.test(path)) window.dispatchEvent(new Event('moata-calls-denied'))
    if (response.status === 403 && path.startsWith('/lost-items?')) window.dispatchEvent(new Event('moata-lost-items-denied'))
  }
  if (!response.ok || !envelope) throw new ApiError(response.status, envelope?.message ?? '잠시 후 다시 시도해 주세요.')
  return envelope.data
}

export async function logIn(operator_account: string, password: string): Promise<Operator> {
  clearToken()
  const { access_token, ...operator } = await request<Operator & { access_token: string }>('POST', '/auth/sessions', { operator_account, password })
  sessionStorage.setItem(KEY, access_token)
  return operator
}
