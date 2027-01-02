export type Kind = 'DRIVER_LICENSE' | 'TAXI_LICENSE' | 'VEHICLE_REGISTRATION' | 'DRIVER_PHOTO';
export type TaxiType = 'MEDIUM' | 'LARGE' | 'DELUXE';
export type Vehicle = { plate_number: string; taxi_type: TaxiType; capacity: number };
export type Ownership = 'PERSONAL' | 'CORPORATE';
/** 심사받는 차량. 회사 이름은 법인택시만 있다. 모델과 색상은 이 항목이 생기기 전의 신청이면 비어 있다. */
export type VehicleForm = Vehicle & { ownership: Ownership; company_name: string | null; model: string | null; color: string | null };
export type ApplicationType = 'SIGNUP' | 'VEHICLE_CHANGE';
export type Application = {
  application_id: string;
  type: ApplicationType;
  status: 'SUBMITTED' | 'NEEDS_INFO' | 'APPROVED' | 'REJECTED';
  reason: string | null;
  submitted_at: string;
  reviewed_at: string | null;
  vehicle: VehicleForm;
  documents: { document_id: string; kind: Kind; result: 'PENDING' | 'VERIFIED' | 'RESUBMIT' }[];
};

const REQUIRED: Record<ApplicationType, Kind[]> = {
  SIGNUP: ['DRIVER_PHOTO', 'DRIVER_LICENSE', 'TAXI_LICENSE', 'VEHICLE_REGISTRATION'],
  VEHICLE_CHANGE: ['VEHICLE_REGISTRATION'],
};
const compact = (plate: string) => plate.replace(/\s/g, '');

export function missingKinds(type: ApplicationType, previous: Application | null, vehicle: Omit<VehicleForm, 'model' | 'color'>, licenseNo: string): Kind[] {
  if (previous?.status !== 'NEEDS_INFO') return REQUIRED[type];
  const old = previous.vehicle;
  const sameVehicle = compact(old.plate_number) === compact(vehicle.plate_number) && old.taxi_type === vehicle.taxi_type && old.capacity === vehicle.capacity
    && old.ownership === vehicle.ownership && old.company_name === vehicle.company_name;
  const kept = previous.documents.filter(
    ({ kind, result }) => result === 'VERIFIED' && (kind !== 'VEHICLE_REGISTRATION' || sameVehicle) && (kind !== 'TAXI_LICENSE' || !licenseNo),
  );
  return REQUIRED[type].filter((kind) => !kept.some((document) => document.kind === kind));
}
