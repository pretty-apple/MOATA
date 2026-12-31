import { useEffect, useMemo, useState } from 'react';

import { decodePolyline } from '../pickup/walk';
import { RideMap } from '../riding/map';
import type { LatLng } from '../riding/map-props';
import { getRouteEstimate } from './api';

type End = LatLng & { name: string | null; address: string | null };
type Props = { origin: End; destination: End; height: number };

export function RouteMap({ origin, destination, height }: Props) {
  const from = { ...origin, name: origin.name ?? '출발지', address: origin.address ?? '' };
  const to = { ...destination, name: destination.name ?? '목적지', address: destination.address ?? '' };
  const key = [from.lat, from.lng, to.lat, to.lng].join('/');
  const [path, setPath] = useState({ key: '', polyline: '' });
  useEffect(() => {
    let isHere = true;
    getRouteEstimate({ origin: from, destination: to }).then(({ polyline }) => isHere && setPath({ key, polyline }), () => {});
    return () => {
      isHere = false;
    };
  }, [key]);
  const line = useMemo(() => (path.key === key ? decodePolyline(path.polyline) : []), [path, key]);
  return <RideMap key={key} line={line} pins={[{ ...from, order: 1, isMine: false }, { ...to, order: 2, isMine: true }]} car={null} fit={line.length ? 1 : 0} height={height} />;
}
