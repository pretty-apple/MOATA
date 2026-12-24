import type { Kind, TaxiType, Vehicle } from './documents';

export const KINDS: Record<Kind, string> = { DRIVER_LICENSE: '운전면허증', TAXI_LICENSE: '택시운전자격증', VEHICLE_REGISTRATION: '차량등록증' };
export const TAXI_TYPES: Record<TaxiType, string> = { MEDIUM: '중형', LARGE: '대형', DELUXE: '모범' };

export const vehicleRows = (vehicle: Vehicle): [string, string][] => [
  ['차량번호', vehicle.plate_number],
  ['차종', TAXI_TYPES[vehicle.taxi_type]],
  ['최대 탑승 인원', `${vehicle.capacity}명`],
];
