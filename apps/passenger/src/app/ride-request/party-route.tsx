import { useLocalSearchParams, useRouter } from 'expo-router';
import { useMemo } from 'react';

import { api, useSession } from '../../features/auth/api';
import { createPartyApi } from '../../features/party/api';
import { RoutesScreen } from '../../features/party/routes';
import { confirmHref, PATHS, readRideConditions, readRidePlan } from '../../features/ride-request/handoff';
import { RestartRide } from '../../features/ride-request/restart';

/**
 * P06 일행 경로 확인. 주소의 groupId로 일행의 최신 경로를 불러온다. 주소에 옛 routePlanId가 남아 있어도 쓰지 않는다.
 *
 * 대표인지, 일행끼리만 타는지, 신청 전인지를 하나씩 알려 주는 응답이 아직 없다. 주소의 값은 누구나 고칠 수 있어 근거로 쓰지 않고 RoutesScreen에
 * 넘기지 않는다. 그동안 P07로 넘어가기는 막힌다. 순서 변경은 일행의 최신 경로 조회가 허용한 때만 열고, 저장할 때 서버가 다시 검사한다.
 * 만들기와 본인 확인도 서버가 권한을 검사한다.
 */
export default function PartyRoute() {
  const router = useRouter();
  const params = useLocalSearchParams();
  const { tokens, session } = useSession();
  // 계정이 바뀌면 앞 계정의 요청을 새 계정으로 보내지 않고, 늦게 온 답도 버린다
  const partyApi = useMemo(() => createPartyApi(api.inSession(session)), [session]);
  const plan = readRidePlan(params);
  const conditions = readRideConditions(params);
  if (!tokens) return null;
  if (!plan || !conditions?.groupId) return <RestartRide />;
  const { groupId, readyInMinutes, detourLimitMinutes } = conditions;
  return (
    <RoutesScreen
      api={partyApi} accountId={String(session)} groupId={groupId}
      onBack={() => (router.canGoBack() ? router.back() : router.replace(PATHS.route))}
      ride={{ readyInMinutes, detourLimitMinutes, openReview: (next) => router.push(confirmHref(plan, { ...conditions, ...next })) }}
    />
  );
}
