import type { LatLng } from './guide';

export type MapStop = LatLng & { name: string; order?: number; active: boolean };
export type MapProps = { line: LatLng[]; stops: MapStop[]; car: LatLng & { heading: number }; follow: boolean; moveMs: number };
