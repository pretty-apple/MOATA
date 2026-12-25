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
  REFUND: '환불', RECHECK: '결과 재확인', DUPLICATE_CORRECTION: '중복 결제 정정', CARD_CHANGE: '카드 변경',
  QUEUED: '대기', PROCESSING: '처리 중', CHECKING: '확인 중', SYSTEM: '시스템',
  OPERATOR: '운영자', APPLICATION: '심사 신청', CASE: '문의', API: '요청 주소',
}

export const label = (code: string | null) => (code === null ? '-' : (LABELS[code] ?? code))
export const time = (at: string | null) => (at ? new Date(at).toLocaleString('ko-KR') : '-')
