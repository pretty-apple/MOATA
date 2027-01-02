import { Button, Note, Screen } from '@moata/shared';
import { useRouter } from 'expo-router';

import { api } from '../auth/api';
import type { Mode } from '../party/api';
import { rideFlow } from './api';
import { STOP_TEXT, type PartyBlock } from './conditions';
import { conditionsHref, partyRouteHref, PATHS, type RideConditions, type RideRoute } from './handoff';

type Router = ReturnType<typeof useRouter>;

/** 신청 화면을 모두 닫고 연다. 뒤로 가도 신청 화면으로 돌아오지 않는다. */
export function openOnly(router: Router, next: { pathname: string; params: Record<string, string> }) {
  if (!router.canDismiss()) return router.replace(next);
  router.dismissAll();
  router.push(next);
}

/** P05. 새 일행을 만들 때 P02에서 고른 위치부터 시작한다. 위치를 다시 재면 신청할 때 어긋난다. */
export function openParty(router: Router, { origin, destination }: RideRoute, mode?: Mode) {
  rideFlow(api.getSession()).start = { origin, destination, mode };
  router.push({ pathname: '/me/party', params: { from: 'ride' } });
}

/** 지금 일행으로 이어 갈 수 없는 이유와 고칠 화면. 진행 중인 호출이 있으면 그 호출로 보낸다. */
export function PartyStop({ block, plan, conditions, mode }: { block: PartyBlock; plan: RideRoute; conditions?: RideConditions; mode?: Mode }) {
  const router = useRouter();
  if (block.kind === 'CALL') {
    return (
      <>
        <Note title="진행 중인 호출이 있어요">새로 신청하지 않고 그 호출을 이어서 볼 수 있어요.</Note>
        <Button title="호출 보기" onPress={() => openOnly(router, { pathname: '/calls/[callId]', params: { callId: block.callId } })} />
      </>
    );
  }
  const { title, note, fix } = STOP_TEXT[block.kind];
  return (
    <>
      <Note title={title}>{note}</Note>
      {fix === 'PARTY' ? <Button title="일행 확인하기" onPress={() => openParty(router, plan, mode)} /> : null}
      {fix === 'CONDITIONS' ? <Button title="조건 다시 확인하기" onPress={() => router.dismissTo(conditionsHref(plan))} /> : null}
      {/* 이 화면을 닫고 연다. 뒤로 가기로 옛 경로를 다시 신청하지 않게 한다 */}
      {fix === 'ROUTE' && conditions ? <Button title="일행 경로 다시 확인하기" onPress={() => router.dismissTo(partyRouteHref(plan, conditions))} /> : null}
    </>
  );
}

/** 앞 화면의 값을 받지 못했을 때. 주소를 직접 열었거나 값이 빠졌다. */
export function RestartRide() {
  const router = useRouter();
  return (
    <Screen title="처음부터 다시 골라 주세요" footer={<Button title="출발지와 목적지 고르기" onPress={() => router.replace(PATHS.route)} />}>
      <Note title="앞 화면에서 고른 내용을 받지 못했어요." />
    </Screen>
  );
}
