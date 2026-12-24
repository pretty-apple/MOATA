export type Kind = 'DRIVER_LICENSE' | 'TAXI_LICENSE' | 'VEHICLE_REGISTRATION' | 'DRIVER_PHOTO';
export type TaxiType = 'MEDIUM' | 'LARGE' | 'DELUXE';
export type Vehicle = { plate_number: string; taxi_type: TaxiType; capacity: number };
export type ApplicationType = 'SIGNUP' | 'VEHICLE_CHANGE';
export type Application = {
  application_id: string;
  type: ApplicationType;
  status: 'SUBMITTED' | 'NEEDS_INFO' | 'APPROVED' | 'REJECTED';
  reason: string | null;
  submitted_at: string;
  reviewed_at: string | null;
  vehicle: Vehicle;
  documents: { document_id: string; kind: Kind; result: 'PENDING' | 'VERIFIED' | 'RESUBMIT' }[];
};

const REQUIRED: Record<ApplicationType, Kind[]> = {
  SIGNUP: ['DRIVER_PHOTO', 'DRIVER_LICENSE', 'TAXI_LICENSE', 'VEHICLE_REGISTRATION'],
  VEHICLE_CHANGE: ['VEHICLE_REGISTRATION'],
};
const compact = (plate: string) => plate.replace(/\s/g, '');

export function missingKinds(type: ApplicationType, previous: Application | null, vehicle: Vehicle, licenseNo: string): Kind[] {
  if (previous?.status !== 'NEEDS_INFO') return REQUIRED[type];
  const old = previous.vehicle;
  const sameVehicle = compact(old.plate_number) === compact(vehicle.plate_number) && old.taxi_type === vehicle.taxi_type && old.capacity === vehicle.capacity;
  const kept = previous.documents.filter(
    ({ kind, result }) => result === 'VERIFIED' && (kind !== 'VEHICLE_REGISTRATION' || sameVehicle) && (kind !== 'TAXI_LICENSE' || !licenseNo),
  );
  return REQUIRED[type].filter((kind) => !kept.some((document) => document.kind === kind));
}
