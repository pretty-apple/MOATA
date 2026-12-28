import * as Location from 'expo-location';

/** 위치를 쓸 수 없는 이유와 푸는 방법. 쓸 수 있으면 빈 문자열이다. */
export async function locationProblem(canAsk: boolean): Promise<string> {
  let permission = await Location.getForegroundPermissionsAsync();
  if (!permission.granted && canAsk) permission = await Location.requestForegroundPermissionsAsync();
  if (!permission.granted) return '휴대폰 설정에서 위치 사용을 허용해 주세요.';
  if (permission.android?.accuracy === 'coarse' || permission.ios?.accuracy === 'reduced') return '휴대폰 설정에서 정확한 위치를 허용해 주세요.';
  return (await Location.hasServicesEnabledAsync()) ? '' : '휴대폰의 위치 기능을 켜 주세요.';
}
