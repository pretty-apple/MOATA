import { ApiError, getToken, request } from './client.ts'

export type Page<T> = { items: T[]; page: number; size: number; total_count: number }
export type Customer = { customer_id: string; customer_no: string; display_name: string; phone: string | null; status: string; joined_at: string }
export type CustomerDetail = Customer & {
  phone_verified: boolean; identity_verified: boolean; last_trip_id: string | null; unpaid_amount_krw: number; active_sanction_id: string | null
}
export type Call = {
  call_id: string; call_no: string; representative_customer_id: string | null; headcount: number; mode: string; status: string
  zone_name: string | null; driver_id: string | null; trip_id: string | null; is_reassigned: boolean; requested_at: string
}
export type Trip = {
  trip_id: string; trip_no: string; status: string; driver_id: string; plate_number: string; party_count: number; passenger_count: number
  assigned_at: string; started_at: string | null; ended_at: string | null
}
export type Order = {
  order_id: string; trip_id: string; representative_customer_id: string | null; final_fare_krw: number; discount_krw: number
  approved_krw: number; refunded_krw: number; net_paid_krw: number; unpaid_krw: number; status: string; created_at: string
  my_share_id: string | null; my_share_amount_krw: number | null
}
export type Case = {
  case_id: string; case_no: string; kind: string; category: string; summary: string; reporter_type: string; reporter_id: string
  assignee_id: string | null; priority: string; status: string; version: number; created_at: string; relation: string
}

export type Failure = { status: number; message: string }
export type Result<T> = { data: T; failure?: undefined } | { data?: undefined; failure: Failure }

export const customerPath = (id: string) => `/customers/${encodeURIComponent(id)}`
export const pagePath = (path: string, query: string, page: number) => `${path}?${query && `${query}&`}page=${page}`

const DAY = 86_400_000

/** 화면에서 고른 한국 날짜(from_day, to_day)를 API의 from과 to로 바꾼다.
 *
 * 브라우저의 시간대와 상관없이 한국 자정을 UTC로 보낸다. API의 to는 그 시각을 빼므로, 끝 날짜가 들어가도록 다음 날 자정을 보낸다.
 */
export function koreanPeriod(query: string): string {
  const params = new URLSearchParams(query)
  for (const [name, days] of [['from', 0], ['to', 1]] as const) {
    const day = params.get(`${name}_day`)
    params.delete(`${name}_day`)
    if (day) params.set(name, new Date(Date.parse(`${day}T00:00:00+09:00`) + days * DAY).toISOString().replace('.000Z', 'Z'))
  }
  return params.toString()
}

/** 조회 하나를 시작하고 멈추는 함수를 준다.
 *
 * 멈췄거나, 기다리는 사이 로그아웃했거나, 다른 세션이 됐으면 늦게 온 성공도 실패도 알리지 않는다.
 * 조회마다 따로 멈추므로 A→B→A로 돌아와도 처음 A의 응답이 지금 A에 섞이지 않는다.
 */
export function start<T>(path: string, apply: (result: Result<T>) => void, isExpected: (data: T) => boolean = () => true): () => void {
  const token = getToken()
  let current = true
  const show = (result: Result<T>) => {
    if (current && token !== null && token === getToken()) apply(result)
  }
  request<T>('GET', path).then(
    (data) => show(isExpected(data) ? { data } : { failure: { status: 0, message: '요청한 고객과 다른 응답이라 표시하지 않았습니다. 다시 시도해 주세요.' } }),
    (e) => show({ failure: e instanceof ApiError ? { status: e.status, message: e.message } : { status: 0, message: '잠시 후 다시 시도해 주세요.' } }),
  )
  return () => {
    current = false
  }
}
