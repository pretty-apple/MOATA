const LABELS: Record<string, string> = {
  PENDING: '심사 전', ACTIVE: '이용 중', SUSPENDED: '정지', WITHDRAWN: '탈퇴',
  APPROVED: '승인', NEEDS_INFO: '보완 요청', REJECTED: '반려', SUBMITTED: '심사 대기',
  OFFLINE: '근무 안 함', ONLINE: '대기 중', ASSIGNED: '배차됨', ON_TRIP: '운행 중',
  IN_PROGRESS: '진행 중', COMPLETED: '완료', CANCELED: '취소', INTERRUPTED: '중단',
  MEDIUM: '중형', LARGE: '대형', DELUXE: '모범',
  SIGNUP: '가입 심사', VEHICLE_CHANGE: '차량 변경',
  DRIVER_LICENSE: '운전면허증', TAXI_LICENSE: '택시운전자격증', VEHICLE_REGISTRATION: '차량등록증', DRIVER_PHOTO: '얼굴 사진',
  VERIFIED: '확인됨', RESUBMIT: '다시 받기',
  ACCEPTED: '수락', DECLINED: '거절',
  INQUIRY: '문의', REPORT: '신고', LOST: '분실물', FOUND: '습득물',
  RECEIVED: '접수', RESOLVED: '해결', NORMAL: '보통', HIGH: '높음', URGENT: '긴급',
  REPORTER: '접수한 기사', SUBJECT: '신고 대상', CUSTOMER: '승객', DRIVER: '기사',
  PICKUP: '승차', DROPOFF: '하차',
  SUCCEEDED: '성공', FAILED: '실패',
  LOGIN: '로그인', LOGOUT: '로그아웃', APPLICATION_READ: '심사 신청 조회', APPLICATION_DECIDE: '심사 결정', DRIVER_READ: '기사 조회', DRIVER_CASES_READ: '기사 신고 조회', TRIP_READ: '운행 조회', TRIP: '운행',
  DRIVER_REVIEW: '기사·차량 심사', CASE_READ: '문의 조회', CASE_WRITE: '문의 처리', PAYMENT_READ: '환불·재확인 조회', AUDIT_READ: '작업 이력 조회',
  PERMISSION_DENIED: '권한 없음', INVALID_CREDENTIALS: '계정 또는 비밀번호가 다름', OPERATOR_INACTIVE: '사용할 수 없는 계정', TOO_MANY_ATTEMPTS: '로그인 시도가 많음',
  REFUND: '환불', RECHECK: '결과 재확인', DUPLICATE_CORRECTION: '중복 결제 정정', CARD_CHANGE: '카드 변경',
  QUEUED: '대기', PROCESSING: '처리 중', CHECKING: '확인 중', SYSTEM: '시스템',
  ESTIMATED: '예상', FINALIZED: '확정', BILLED: '청구됨', VOIDED: '청구 취소', PAID: '납부 완료', UNPAID: '미납',
  REQUESTED: '접수', REVIEWING: '검토 중', REFUNDED: '환불 완료', APPROVAL: '승인', CANCEL: '승인 취소',
  INITIAL: '첫 결제', RETRY: '재결제', REPLACEMENT: '카드 변경',
  SOLO: '혼자', PARTY_ONLY: '우리 일행만', EXTERNAL_POOL: '다른 팀과 함께', SAME_GENDER: '동성만', ANY: '상관없음',
  BILLING_CHARGE: '보류 해제·청구', BILLING_VOID: '청구 취소', ORDER_SHARE: '분담금',
  OPERATOR: '운영자', APPLICATION: '심사 신청', CASE: '문의', API: '요청 주소',
}

export const label = (code: string | null) => (code === null ? '-' : (Object.hasOwn(LABELS, code) ? LABELS[code] : code))
export const time = (at: string | null) => (at ? new Date(at).toLocaleString('ko-KR') : '-')
export const won = (amount: number | null) => (amount === null ? '-' : `${amount.toLocaleString('ko-KR')}원`)
/** 결제의 PENDING은 심사 전이 아니라 결제사에 요청하는 중이다. */
export const payment = (status: string) => (status === 'PENDING' ? '결제 요청 중' : label(status))
