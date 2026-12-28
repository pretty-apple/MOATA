import { Note, Rows, Screen } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';

import { PATHS, readRidePlan } from '../../features/ride-request/handoff';
import { RestartRide } from '../../features/ride-request/restart';

/** P04 동승 조건. 임시: 받은 값만 보여 준다. 만들 때 이 파일을 통째로 바꾸고, 다음 화면은 confirmHref(plan, conditions)로 연다. */
export default function Conditions() {
  const router = useRouter();
  const plan = readRidePlan(useLocalSearchParams());
  if (!plan) return <RestartRide />;
  const { origin, destination, pickupZone } = plan;
  return (
    <Screen title="같이 타기 설정" onBack={() => (router.canGoBack() ? router.back() : router.replace(PATHS.route))}>
      <Note title="동승 조건 화면을 준비하고 있어요." />
      <Rows
        items={[
          ['출발지', `${origin.name}\n${origin.address}\n${origin.lat}, ${origin.lng}`],
          ['목적지', `${destination.name}\n${destination.address}\n${destination.lat}, ${destination.lng}`],
          ['승차장', pickupZone ? `${pickupZone.pickupZoneName}\n${pickupZone.pickupZoneId}` : '정하지 않음'],
        ]}
      />
    </Screen>
  );
}
