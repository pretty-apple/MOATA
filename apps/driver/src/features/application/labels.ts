import type { Kind, Ownership, TaxiType, VehicleForm } from './documents';

export const KINDS: Record<Kind, string> = { DRIVER_PHOTO: '얼굴 사진', DRIVER_LICENSE: '운전면허증', TAXI_LICENSE: '택시운전자격증', VEHICLE_REGISTRATION: '차량등록증' };
export const TAXI_TYPES: Record<TaxiType, string> = { MEDIUM: '중형', LARGE: '대형', DELUXE: '모범' };
export const OWNERSHIPS: Record<Ownership, string> = { PERSONAL: '개인택시', CORPORATE: '법인택시' };

export const vehicleRows = (vehicle: VehicleForm): [string, string][] => [
  ['운행 형태', OWNERSHIPS[vehicle.ownership]],
  ...(vehicle.company_name ? [['소속 회사', vehicle.company_name] as [string, string]] : []),
  ['차량번호', vehicle.plate_number],
  ['차종', TAXI_TYPES[vehicle.taxi_type]],
  ...(vehicle.model || vehicle.color ? [['모델과 색상', [vehicle.color, vehicle.model].filter(Boolean).join(' ')] as [string, string]] : []),
  ['최대 탑승 인원', `${vehicle.capacity}명`],
];
export const RESULTS = { PENDING: '제출 완료', VERIFIED: '확인 완료', RESUBMIT: '다시 제출' };
