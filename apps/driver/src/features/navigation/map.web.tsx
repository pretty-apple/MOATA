import { Failure } from '@moata/shared';

import type { MapProps } from './map-props';

export function NavigationMap(_: MapProps) {
  return <Failure>지도는 아이폰·안드로이드 앱에서만 볼 수 있어요.</Failure>;
}
