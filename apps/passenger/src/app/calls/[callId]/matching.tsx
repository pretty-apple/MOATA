import { Redirect, useLocalSearchParams } from 'expo-router';

import { readCreatedCall } from '../../../features/ride-request/handoff';
import { RestartRide } from '../../../features/ride-request/restart';

/** P18도 로그인 복구와 현재 호출 재조회가 있는 공통 진입점을 사용한다. */
export default function Matching() {
  const call = readCreatedCall(useLocalSearchParams());
  if (!call) return <RestartRide />;
  return <Redirect href={{ pathname: '/calls/[callId]', params: { callId: call.callId } }} />;
}
