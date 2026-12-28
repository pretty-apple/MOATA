import { Note, Rows, Screen } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';

import { PATHS, readRideConditions, readRidePlan } from '../../features/ride-request/handoff';
import { RestartRide } from '../../features/ride-request/restart';

/**
 * P06 일행 경로 확인. 임시: 받은 값만 보여 준다. 만들 때 이 파일을 통째로 바꾼다.
 * 전원이 확인하면 confirmHref(plan, { ...conditions, routePlanId })로 P07을 연다. routePlanId는 새로 확인한 경로의 것이다.
 */
export default function PartyRoute() {
  const router = useRouter();
  const params = useLocalSearchParams();
  const plan = readRidePlan(params);
  const conditions = readRideConditions(params);
  if (!plan || !conditions?.groupId) return <RestartRide />;
  return (
    <Screen title="일행 경로 확인" onBack={() => (router.canGoBack() ? router.back() : router.replace(PATHS.route))}>
      <Note title="일행 경로 화면을 준비하고 있어요." />
      <Rows items={[['출발지', plan.origin.name], ['목적지', plan.destination.name], ['일행 번호', conditions.groupId]]} />
    </Screen>
  );
}
