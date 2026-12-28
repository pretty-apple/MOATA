import { Note, Rows, Screen } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';

import { BenefitsLink } from '../../../features/benefits/BenefitsLink';
import { readCreatedCall } from '../../../features/ride-request/handoff';
import { RestartRide } from '../../../features/ride-request/restart';

/** P18 지연 알림과 취소. 임시: 받은 값만 보여 준다. 만들 때 이 파일을 통째로 바꾼다. */
export default function Matching() {
  const router = useRouter();
  const call = readCreatedCall(useLocalSearchParams());
  if (!call) return <RestartRide />;
  return (
    <Screen title="같이 탈 사람을 찾고 있어요" onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))}>
      <Note title="호출을 신청했어요.">탐색 상태 화면을 준비하고 있어요.</Note>
      <Rows items={[['호출 번호', call.callId], ['상태 버전', call.stateVersion === null ? '받지 못함' : String(call.stateVersion)]]} />
      <BenefitsLink callId={call.callId} />
    </Screen>
  );
}
