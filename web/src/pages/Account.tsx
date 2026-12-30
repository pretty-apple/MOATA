import type { Operator } from '../api/client.ts'
import { Icon } from '../components.tsx'

const PERMISSIONS = [
  ['CASE_READ', '문의·상담·분실물 열람'],
  ['CASE_WRITE', '문의·상담·분실물 처리'],
  ['DRIVER_READ', '기사·차량 열람'],
  ['DRIVER_REVIEW', '기사·차량 심사'],
  ['TRIP_READ', '운행 열람'],
  ['PAYMENT_READ', '환불·재확인 열람'],
  ['PAYMENT_WRITE', '환불 요청'],
  ['AUDIT_READ', '작업 이력 열람'],
]

export default function Account({ operator }: { operator: Operator }) {
  return (
    <>
      <h1>운영자 권한</h1>
      <p className="sub">로그인한 담당자가 할 수 있는 일을 확인합니다.</p>
      <section className="card narrow">
        <h2><Icon name="lock" />현재 권한</h2>
        <dl>
          {PERMISSIONS.map(([code, label]) => {
            const allowed = operator.permissions.includes(code)
            return (
              <div key={code}>
                <dt>{label}</dt>
                <dd className={allowed ? 'ok' : 'error'}>{allowed ? '허용' : '제한'}</dd>
              </div>
            )
          })}
        </dl>
        <p className="sub">{new Date(operator.expires_at).toLocaleString('ko-KR')}까지 로그인되어 있습니다.</p>
      </section>
    </>
  )
}
