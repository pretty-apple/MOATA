import { Redirect, useLocalSearchParams } from 'expo-router';

import { readCreatedCall } from '../../../features/ride-request/handoff';
import { RestartRide } from '../../../features/ride-request/restart';

/** 신청 직후의 주소. 어느 화면을 보일지는 호출 진입(index.tsx) 한 곳에서 최신 상태를 조회해 정한다. */
export default function Matching() {
  const call = readCreatedCall(useLocalSearchParams());
  return call ? <Redirect href={{ pathname: '/calls/[callId]', params: { callId: call.callId } }} /> : <RestartRide />;
}
