import { useEffect } from 'react'
import { useFetch } from '../api/useFetch.ts'
import { Back, Badge, Facts, Failed, Icon } from '../components.tsx'
import { label, time, won } from '../labels.ts'
import type { Task } from './PaymentTasks.tsx'

/** 환불·재확인 작업 하나가 어디까지 됐는지. 끝날 때까지 3초마다 다시 조회한다. */
export default function PaymentTask({ id }: { id: string }) {
  const { data: task, error, retry, reload } = useFetch<Task>(`/payment-tasks/${encodeURIComponent(id)}`)
  // 승객의 신고는 운영자가 확인할 때까지 남아 있어 기다리지 않는다
  const isReport = task?.requested_by_type === 'CUSTOMER' && task.kind === 'DUPLICATE_CORRECTION'
  const isWaiting = !!task && !task.completed_at && !isReport
  useEffect(() => {
    if (!isWaiting) return
    const timer = setInterval(reload, 3000)
    return () => clearInterval(timer)
  }, [isWaiting, reload])

  if (error) return <Failed message={error} retry={retry} />
  if (!task) return <p aria-busy="true">불러오고 있어요</p>
  return (
    <>
      <Back to="#payments">환불 관리</Back>
      <h1>{label(task.kind)} 작업</h1>
      <section className="card narrow">
        <h2><Icon name="receipt" />처리 상태 <Badge code={task.status} /></h2>
        <p role="status" className={task.status === 'SUCCEEDED' ? 'ok' : task.status === 'FAILED' ? 'error' : 'warn'}>
          {task.status === 'SUCCEEDED' ? '끝났습니다.'
            : task.status === 'FAILED' ? `실패했습니다. ${task.fail_reason ?? ''}`
            : isReport ? '승객의 신고입니다. 증빙을 확인해 환불하거나 문의를 닫으면 끝납니다.'
            : '처리하고 있습니다. 끝나면 이 화면이 바뀝니다.'}
        </p>
        <Facts items={{
          '작업 ID': task.task_id, '결제 ID': <a href={`#refund/${task.payment_id}`}>{task.payment_id}</a>,
          금액: won(task.amount_krw),
          '요청한 쪽': task.operator_id ? `운영자 ${task.operator_id}` : label(task.requested_by_type),
          접수: time(task.queued_at), 완료: time(task.completed_at),
        }} />
        {task.kind === 'RECHECK' && task.status === 'SUCCEEDED' && <p className="sub">결제가 승인됐는지는 결제 ID를 눌러 확인하세요.</p>}
      </section>
    </>
  )
}
