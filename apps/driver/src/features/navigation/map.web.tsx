import { Failure } from '@moata/shared';

export function NavigationMap(_: { center: { latitude: number; longitude: number } }) {
  return <Failure>지도는 아이폰·안드로이드 앱에서만 볼 수 있어요.</Failure>;
}
