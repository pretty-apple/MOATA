const LABELS: Record<string, string> = {
  PENDING: '심사 전', ACTIVE: '이용 중', SUSPENDED: '정지', WITHDRAWN: '탈퇴',
  APPROVED: '승인', NEEDS_INFO: '보완 요청', REJECTED: '반려', SUBMITTED: '심사 대기',
  OFFLINE: '근무 안 함', ONLINE: '대기 중', ASSIGNED: '배차됨', ON_TRIP: '운행 중',
  IN_PROGRESS: '진행 중', COMPLETED: '완료', CANCELED: '취소', INTERRUPTED: '중단',
  MEDIUM: '중형', LARGE: '대형', DELUXE: '모범',
  PERSONAL: '개인택시', CORPORATE: '법인택시',
  SIGNUP: '가입 심사', VEHICLE_CHANGE: '차량 변경',
  DRIVER_LICENSE: '운전면허증', TAXI_LICENSE: '택시운전자격증', VEHICLE_REGISTRATION: '차량등록증', DRIVER_PHOTO: '얼굴 사진',
  VERIFIED: '확인됨', RESUBMIT: '다시 받기',
  ACCEPTED: '수락', DECLINED: '거절',
  INQUIRY: '문의', REPORT: '신고', LOST: '분실물', FOUND: '습득물',
  RECEIVED: '접수', RESOLVED: '해결', NORMAL: '보통', HIGH: '높음', URGENT: '긴급',
  REPORTER: '접수한 기사', SUBJECT: '신고 대상', CUSTOMER: '승객', DRIVER: '기사',
  PICKUP: '승차', DROPOFF: '하차',
  PROVISIONAL: '배차 진행 중', CONFIRMED: '배정 확정', BOARDED: '탑승', UNMATCHED: '미배차', NO_SHOW: '미탑승',
  REP_PENDING: '대표 동의 대기', DRIVER_PENDING: '기사 찾는 중', CLOSED: '종료', HELD: '임시 확보', RESERVED: '예약됨', RELEASED: '반환됨',
  REP_ACCEPTED: '대표 동의', REP_DECLINED: '대표 거절', DRIVER_REQUESTED: '기사에게 요청', DRIVER_ACCEPTED: '기사 수락', DRIVER_DECLINED: '기사 거절', DRIVER_TIMEOUT: '기사 응답 없음', DRIVER_SHIFT_ENDED: '기사 영업 종료',
  REP_REJECTED: '대표가 거절함', REP_TIMEOUT: '대표 응답 시간 지남', NO_DRIVER: '수락한 기사 없음', RECHECK_FAILED: '확정 전 재검사 실패', HOLD_EXPIRED: '확보 시간 지남', CALL_CANCELED: '승객이 취소함', CALL_CHANGED: '호출 내용 바뀜',
  TIMEOUT: '응답 없음', SHIFT_ENDED: '영업 종료', UNAVAILABLE: '지금 갈 수 없음', DRIVER_BUSY: '기사가 다른 운행 중', DRIVER_CANCELED: '기사가 취소함', VEHICLE_BREAKDOWN: '차량 고장', ALL_PARTIES_CANCELED: '모든 일행이 취소함', PARTY_CANCELED: '일행 취소',
  SUCCEEDED: '성공', FAILED: '실패',
  LOGIN: '로그인', LOGOUT: '로그아웃', APPLICATION_READ: '심사 신청 조회', APPLICATION_DECIDE: '심사 결정', DRIVER_READ: '기사 조회', DRIVER_CASES_READ: '기사 신고 조회', TRIP_READ: '운행 조회', TRIP_PARTIES_READ: '운행 일행 조회', TRIP: '운행',
  DRIVER_REVIEW: '기사·차량 심사', CASE_READ: '문의 조회', CASE_WRITE: '문의 처리', PAYMENT_READ: '환불·재확인 조회', AUDIT_READ: '작업 이력 조회',
  PERMISSION_DENIED: '권한 없음', INVALID_CREDENTIALS: '계정 또는 비밀번호가 다름', OPERATOR_INACTIVE: '사용할 수 없는 계정', TOO_MANY_ATTEMPTS: '로그인 시도가 많음',
  REFUND: '환불', RECHECK: '결과 재확인', DUPLICATE_CORRECTION: '중복 결제 정정', CARD_CHANGE: '카드 변경',
  QUEUED: '대기', PROCESSING: '처리 중', CHECKING: '확인 중', SYSTEM: '시스템',
  ESTIMATED: '예상', FINALIZED: '확정', BILLED: '청구됨', VOIDED: '청구 취소', PAID: '납부 완료', UNPAID: '미납',
  REQUESTED: '접수', REVIEWING: '검토 중', REFUNDED: '환불 완료', APPROVAL: '승인', CANCEL: '승인 취소',
  RESERVATION_CHANGED: '예약 변경',
  INITIAL: '첫 결제', RETRY: '재결제', REPLACEMENT: '카드 변경',
  SOLO: '혼자', PARTY_ONLY: '우리 일행만', EXTERNAL_POOL: '다른 팀과 함께', SAME_GENDER: '동성만', ANY: '상관없음',
  BILLING_CHARGE: '보류 해제·청구', BILLING_VOID: '청구 취소', ORDER_SHARE: '분담금',
  PROPOSED: '제안 중', MATCHED: '합승 확정', POOL: '합승',
  WAITING: '승차 대기', CHECKED_IN: '승차장 도착', PIN_VERIFIED: 'PIN 확인됨', ALIGHTED: '하차',
  OPERATOR: '운영자', APPLICATION: '심사 신청', CASE: '문의', API: '요청 주소',
  LOST_ITEM_LINK: '분실·습득 연결', LOST_ITEM_UNLINK: '분실·습득 연결 해제', LOST_ITEM_HANDOVER: '분실물 인계 완료', LOST_ITEM_PAIR: '분실·습득 연결',
}

export const label = (code: string | null) => (code === null ? '-' : (Object.hasOwn(LABELS, code) ? LABELS[code] : code))
export const won = (amount: number | null) => (amount === null ? '-' : `${amount.toLocaleString('ko-KR')}원`)
/** 결제의 PENDING은 심사 전이 아니라 결제사에 요청하는 중이다. */
export const payment = (status: string) => (status === 'PENDING' ? '결제 요청 중' : label(status))
export const passenger = (status: string) => (status === 'RECHECK' ? '탑승 재확인' : label(status))
const LOST_ITEM: Record<string, string> = { UNMATCHED: '연결 전', MATCHED: '연결됨', HANDED_OVER: '인계 완료' }
export const lostItem = (status: string) => LOST_ITEM[status] ?? status
const KOREA = { timeZone: 'Asia/Seoul' }
export const time = (at: string | null) => (at ? new Date(at).toLocaleString('ko-KR', KOREA) : '-')
export const seconds = (at: string) => new Date(at).toLocaleTimeString('ko-KR', KOREA)

export type Tone = 'primary' | 'bad' | 'plain'
const TONES: Record<Exclude<Tone, 'plain'>, string[]> = {
  bad: ['CANCELED', 'INTERRUPTED', 'FAILED', 'REJECTED', 'SUSPENDED', 'NO_SHOW', 'DECLINED', 'UNPAID', 'URGENT', 'PERMISSION_DENIED', 'INVALID_CREDENTIALS', 'OPERATOR_INACTIVE', 'TOO_MANY_ATTEMPTS'],
  primary: [
    'ACTIVE', 'APPROVED', 'VERIFIED', 'ONLINE', 'ASSIGNED', 'ON_TRIP', 'IN_PROGRESS', 'COMPLETED', 'RESOLVED', 'ACCEPTED',
    'PROVISIONAL', 'CONFIRMED', 'BOARDED', 'CHECKED_IN', 'PIN_VERIFIED', 'ALIGHTED', 'PROPOSED', 'MATCHED', 'HANDED_OVER',
    'PROCESSING', 'REVIEWING', 'SUCCEEDED', 'REFUNDED', 'FINALIZED', 'BILLED', 'PAID', 'ISSUED', 'ACTIONED', 'OVERTURNED',
  ],
}
export const tone = (code: string | null | undefined): Tone => (!code ? 'plain' : TONES.bad.includes(code) ? 'bad' : TONES.primary.includes(code) ? 'primary' : 'plain')

const EVENT_BAD = /DECLINED|REJECTED|TIMEOUT|CANCEL|SHIFT_ENDED|NO_DRIVER|DRIVER_BUSY|FAILED|EXPIRED|UNAVAILABLE|BREAKDOWN|INTERRUPTED|NO_SHOW/
export const eventTone = (kind: string, reason: string | null): Tone => (EVENT_BAD.test(`${kind} ${reason ?? ''}`) ? 'bad' : label(kind) === kind ? 'plain' : 'primary')
