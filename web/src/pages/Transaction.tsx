import { useFetch } from '../api/useFetch.ts'
import { Back, Badge, Facts, Failed, Icon } from '../components.tsx'
import { label, time, won } from '../labels.ts'
import type { Transaction as Listed } from './Orders.tsx'

type Detail = Listed & { fail_reason: string | null; share_id: string }

/** 결제사와 주고받은 승인이나 취소 한 건. 실패했으면 그 까닭까지 본다. */
export default function Transaction({ id }: { id: string }) {
  const { data, error, retry } = useFetch<Detail>(`/transactions/${encodeURIComponent(decodeURIComponent(id))}`)
  if (error) return <Failed message={error} retry={retry} />
  if (!data) return <p aria-busy="true">불러오고 있어요</p>
  return (
    <>
      <Back to={`#orders/${encodeURIComponent(data.order_id)}`}>주문 {data.order_id}</Back>
      <h1>결제사 거래</h1>
      <section className="card narrow">
        <h2><Icon name="card" />{label(data.kind)} {won(data.amount_krw)} <Badge code={data.status} /></h2>
        <Facts items={{
          '거래 ID': data.transaction_id,
          '실패한 까닭': data.fail_reason, 시각: time(data.occurred_at), '결제사 번호': data.provider_ref,
          '결제 ID': <a href={`#refund/${encodeURIComponent(data.payment_id)}`}>{data.payment_id}</a>, '분담금 ID': data.share_id,
        }} />
      </section>
    </>
  )
}
