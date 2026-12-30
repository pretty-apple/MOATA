import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ApiError, request, type Operator } from '../api/client.ts'
import { useFetch } from '../api/useFetch.ts'
import { Badge, Facts, Failed, Icon, Table } from '../components.tsx'
import { label, payment as paymentLabel, time, won } from '../labels.ts'
import type { OrderDetail, Payment, Transaction } from './Orders.tsx'

type RefundRow = { refund_id: string; amount_krw: number; status: string; reason: string; requested_at: string; fail_reason: string | null }
type Task = { task_id: string; kind: string; amount_krw: number | null; status: string; requested_by_type: string; queued_at: string; completed_at: string | null; fail_reason: string | null }
type Page<T> = { items: T[]; total_count: number }

const REASONS = ['같은 분담금 중복 승인', '요금 조정 · 과다 청구분 정정', '현장에서도 결제함', '운행 중단']
const sum = (items: { amount_krw: number }[]) => items.reduce((total, item) => total + item.amount_krw, 0)

export default function Refund({ id, operator }: { id: string | undefined; operator: Operator }) {
  function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const found = String(new FormData(event.currentTarget).get('payment_id')).trim()
    if (found) window.location.hash = `refund/${encodeURIComponent(found)}`
  }
  const paymentId = id && decodeURIComponent(id)
  return (
    <>
      <h1>환불 요청</h1>
      <p className="sub">결제 ID로 원승인과 기존 환불을 조회합니다. 처리 중인 환불도 빼서 중복 환불을 막습니다.</p>
      <form className="filter" onSubmit={search}>
        <label>결제 ID<input name="payment_id" maxLength={50} required defaultValue={paymentId} /></label>
        <button><Icon name="search" />검색</button>
      </form>
      <p className="sub">결제 ID를 모르면 <a href="#orders">주문·결제</a>에서 찾으세요.</p>
      {paymentId && <Find paymentId={paymentId} operator={operator} />}
    </>
  )
}

/** 결제 ID로 주문을 찾는다. 결제사 기록이 하나도 없으면 돌려줄 돈도 없다. */
function Find({ paymentId, operator }: { paymentId: string; operator: Operator }) {
  const { data, error, retry } = useFetch<{ items: Transaction[] }>(`/payments/${encodeURIComponent(paymentId)}/transactions`)
  if (error) return <Failed message={error} retry={retry} />
  if (!data) return <p aria-busy="true">불러오고 있어요</p>
  if (data.items.length === 0) return <section className="card"><p>결제사에서 승인된 기록이 없어 환불할 금액이 없습니다.</p></section>
  return <Review paymentId={paymentId} orderId={data.items[0].order_id} operator={operator} />
}

function Review({ paymentId, orderId, operator }: { paymentId: string; orderId: string; operator: Operator }) {
  const order = useFetch<OrderDetail>(`/orders/${orderId}`)
  const payments = useFetch<{ items: Payment[] }>(`/orders/${orderId}/payments`)
  const transactions = useFetch<Page<Transaction>>(`/transactions?size=100&order_id=${orderId}`)
  const refunds = useFetch<Page<RefundRow>>(`/refunds?size=100&keyword=${encodeURIComponent(paymentId)}`)
  const tasks = useFetch<Page<Task>>(`/payment-tasks?size=100&keyword=${encodeURIComponent(paymentId)}`)
  const all = [order, payments, transactions, refunds, tasks]
  const reload = () => all.forEach((one) => one.reload())
  // 승객의 신고는 운영자가 확인할 때까지 남아 있어 기다리지 않는다
  const isWaiting = tasks.data?.items.some((t) => !t.completed_at && t.requested_by_type !== 'CUSTOMER')
  const latest = useRef(reload)
  useEffect(() => {
    latest.current = reload
  })
  useEffect(() => {
    if (!isWaiting) return
    const timer = setInterval(() => latest.current(), 3000)
    return () => clearInterval(timer)
  }, [isWaiting])

  const failed = all.find((one) => one.error)
  if (failed) return <Failed message={failed.error!} retry={() => all.forEach((one) => one.retry())} />
  if (!order.data || !payments.data || !transactions.data || !refunds.data || !tasks.data) return <p aria-busy="true">불러오고 있어요</p>
  const paid = payments.data.items.find((p) => p.payment_id === paymentId)
  const share = order.data.shares.find((s) => s.share_id === paid?.share_id)
  if (!paid || !share) return <Failed message="결제와 연결된 분담금을 찾지 못했습니다." retry={reload} />

  const done = sum(refunds.data.items.filter((r) => r.status === 'REFUNDED'))
  const ongoing = sum(refunds.data.items.filter((r) => ['REQUESTED', 'REVIEWING', 'PROCESSING'].includes(r.status)))
  const siblings = payments.data.items.filter((p) => p.share_id === share.share_id)
  const moves = transactions.data.items.filter((t) => siblings.some((p) => p.payment_id === t.payment_id)).reverse()
  const succeeded = moves.filter((t) => t.status === 'SUCCEEDED')
  const approvals = succeeded.filter((t) => t.kind === 'APPROVAL')
  const kept = sum(approvals) - sum(succeeded.filter((t) => t.kind !== 'APPROVAL'))
  const billed = share.effective_amount_krw - share.discount_krw
  const reports = tasks.data.items.filter((t) => t.kind === 'DUPLICATE_CORRECTION' && t.requested_by_type === 'CUSTOMER' && !t.completed_at)
  return (
    <>
      <div className="columns">
        <section className="card">
          <h2><Icon name="card" />원승인 <Badge code={paid.status} text={paymentLabel(paid.status)} /></h2>
          <div className="quote"><span>승인 금액 · {paid.payment_id}</span><strong>{won(paid.amount_krw)}</strong></div>
          <Facts items={{
            주문: <a href={`#orders/${orderId}`}>{orderId}</a>, 회원: paid.customer_id,
            '끝난 환불': won(done), '처리 중인 환불': won(ongoing), '계산한 환불 금액': won(paid.suggested_refund.amount_krw),
          }} />
          <p className="limit"><span>더 환불할 수 있는 금액</span><strong>{won(paid.refundable_amount_krw)}</strong></p>
          {paid.status === 'APPROVED' && <p className="note">{won(paid.amount_krw)} − {won(done)} − {won(ongoing)} = {won(paid.refundable_amount_krw)}</p>}
        </section>
        {operator.permissions.includes('PAYMENT_WRITE') ? (
          <RefundForm key={`${paid.refundable_amount_krw}-${paid.suggested_refund.amount_krw}`} paid={paid} orderId={orderId} isWaiting={!!isWaiting} onDone={reload} />
        ) : (
          <section className="card"><h2><Icon name="swap" />환불 요청</h2><p>환불은 관리자만 할 수 있습니다.</p></section>
        )}
      </div>
      <section className="card">
        <h2><Icon name="receipt" />같은 분담금의 승인 대조</h2>
        <p className={kept > billed ? 'error' : 'ok'}>
          {kept > billed
            ? `승인이 ${approvals.length}건이고, 낼 금액 ${won(billed)}보다 ${won(kept - billed)} 더 받았습니다.`
            : `낼 금액은 ${won(billed)}, 지금 받아 둔 금액은 ${won(kept)}입니다. 더 받은 돈은 없습니다.`}
        </p>
        {kept > billed && isWaiting && <p className="warn">처리 중인 취소가 있습니다. 끝난 뒤 다시 확인하세요.</p>}
        {reports.length > 0 && <p className="warn">승객이 현장에서도 냈다고 신고했습니다. 결제사 기록에는 보이지 않으니 증빙을 확인하고, 환불할 때 신고의 문의 ID를 적으세요.</p>}
        <Table<Transaction>
          name="같은 분담금의 거래" icon="card" items={moves}
          columns={{
            시각: (t) => time(t.occurred_at),
            '결제 ID': (t) => (t.payment_id === paymentId ? `${t.payment_id} (이 결제)` : <a href={`#refund/${t.payment_id}`}>{t.payment_id}</a>),
            종류: (t) => label(t.kind), 금액: (t) => won(t.amount_krw), 상태: (t) => <Badge code={t.status} />, '결제사 번호': (t) => t.provider_ref ?? '-',
          }}
        />
        {transactions.data.total_count > transactions.data.items.length && <p className="error">거래가 100건을 넘어 일부만 더했습니다.</p>}
      </section>
      <section className="card">
        <h2><Icon name="history" />이 결제의 처리 내역</h2>
        <Table<Task>
          name="처리 내역" icon="history" items={tasks.data.items}
          columns={{
            접수: (t) => time(t.queued_at), 종류: (t) => <a href={`#tasks/${t.task_id}`}>{label(t.kind)}</a>, 금액: (t) => won(t.amount_krw), 상태: (t) => <Badge code={t.status} />,
            '요청한 쪽': (t) => label(t.requested_by_type), 완료: (t) => time(t.completed_at), '실패 이유': (t) => t.fail_reason ?? '-',
          }}
        />
      </section>
    </>
  )
}

function RefundForm({ paid, orderId, isWaiting, onDone }: { paid: Payment; orderId: string; isWaiting: boolean; onDone: () => void }) {
  const limit = paid.refundable_amount_krw
  const suggested = paid.suggested_refund.amount_krw
  const [isFull, setIsFull] = useState(suggested === 0 || suggested === limit)
  const [amount, setAmount] = useState(suggested ? String(suggested) : '')
  const [reason, setReason] = useState('')
  const [caseId, setCaseId] = useState('')
  const [isReviewing, setIsReviewing] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const sent = useRef({ body: '', key: '' })
  if (limit === 0) return <section className="card"><h2><Icon name="swap" />환불 요청</h2><p>{isWaiting ? '접수한 환불을 처리하고 있습니다.' : '더 환불할 수 있는 금액이 없습니다.'}</p></section>
  if (isWaiting) return <section className="card"><h2><Icon name="swap" />환불 요청</h2><p className="warn">앞의 작업을 처리하고 있습니다. 끝나면 다시 요청할 수 있습니다.</p></section>

  const refundKrw = isFull ? limit : Number(amount)
  const isValid = isFull || (Number.isInteger(refundKrw) && refundKrw > 0 && refundKrw < limit)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!isReviewing) return setIsReviewing(true)
    const body = {
      type: isFull ? 'FULL' : 'PARTIAL', amount_krw: refundKrw, order_id: orderId, share_id: paid.share_id,
      reason: reason.trim(), case_id: caseId.trim() || null,
    }
    // 응답을 못 받아 다시 눌러도 같은 요청이면 같은 키를 쓴다. 그래야 두 번 환불되지 않는다
    const text = JSON.stringify(body)
    if (sent.current.body !== text) sent.current = { body: text, key: crypto.randomUUID() }
    setBusy(true)
    setError('')
    try {
      await request('POST', `/payments/${encodeURIComponent(paid.payment_id)}/refunds`, body, sent.current.key)
      onDone()
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.')
      setIsReviewing(false)
      if (e instanceof ApiError && e.status >= 400) onDone()
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="card decision" onSubmit={(event) => void submit(event)}>
      <h2><Icon name="swap" />환불 요청</h2>
      {isReviewing ? (
        <>
          <Facts items={{ '대상 결제': paid.payment_id, '환불할 금액': <strong>{won(refundKrw)}</strong>, '처리 뒤 남는 한도': won(limit - refundKrw), 사유: reason, '문의 ID': caseId || null }} />
          {refundKrw > suggested && <p className="warn">계산한 금액 {won(suggested)}보다 {won(refundKrw - suggested)} 더 환불합니다. 근거를 확인하세요.</p>}
          <p className="warn">접수하면 결제사에 취소를 요청하고 되돌릴 수 없습니다.</p>
          <button className="danger" disabled={busy}>{won(refundKrw)} 환불 접수</button>
          <button type="button" className="soft" disabled={busy} onClick={() => setIsReviewing(false)}>고치기</button>
        </>
      ) : (
        <>
          <fieldset>
            <legend>종류</legend>
            <div className="segment">
              <label className="check"><input type="radio" name="type" checked={isFull} onChange={() => setIsFull(true)} />전액 환불 ({won(limit)})</label>
              <label className="check"><input type="radio" name="type" checked={!isFull} disabled={limit < 2} onChange={() => setIsFull(false)} />부분 환불</label>
            </div>
          </fieldset>
          {!isFull && <label>환불 금액 (최대 {won(limit - 1)})<input type="number" min={1} max={limit - 1} step={1} required value={amount} onChange={(e) => setAmount(e.target.value)} /></label>}
          <label>환불 사유<textarea rows={2} maxLength={500} required value={reason} onChange={(e) => setReason(e.target.value)} /></label>
          <div className="reasons" role="group" aria-label="자주 쓰는 사유">
            {REASONS.map((one) => <button key={one} type="button" className="tab" onClick={() => setReason(one)}>{one}</button>)}
          </div>
          <label>문의 ID (선택)<input maxLength={50} value={caseId} onChange={(e) => setCaseId(e.target.value)} /></label>
          <button disabled={!isValid || !reason.trim()}>환불 내용 확인</button>
        </>
      )}
      {error && <p role="alert" className="error">{error}</p>}
    </form>
  )
}
