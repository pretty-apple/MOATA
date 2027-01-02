import { Button, Note, Screen, color } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { api, useSession } from '../../features/auth/api';
import { createPartyApi } from '../../features/party/api';
import type { Ride } from '../../features/party/readiness';
import { RoutesScreen } from '../../features/party/routes';
import { LoadFailure } from '../../features/pool/controls';
import { useLive } from '../../features/pool/session';
import { rideFlow } from '../../features/ride-request/api';
import { checkRoute, readPartyConditions, readPartyPlan, readRideParty } from '../../features/ride-request/conditions';
import { confirmHref, PATHS, type RideConditions, type RideRoute } from '../../features/ride-request/handoff';
import { PartyStop, RestartRide } from '../../features/ride-request/restart';

/**
 * P06 일행 경로 확인. 주소의 groupId로 일행의 최신 경로를 불러온다. 주소에 옛 routePlanId가 남아 있어도 쓰지 않는다.
 *
 * 대표인지, 어떤 방식으로 타는지, 신청 전인지는 화면을 열 때마다 내 일행을 다시 읽어 정한다. 주소의 값은 누구나 고칠 수 있어 그것과 맞는지만 본다.
 * 순서 변경은 일행의 최신 경로 조회가 허용한 때만 열고, 만들기·순서 변경·본인 확인의 권한은 서버가 다시 검사한다.
 */
export default function PartyRoute() {
  const params = useLocalSearchParams();
  const { tokens, session } = useSession();
  const plan = readPartyPlan(params);
  const conditions = readPartyConditions(params);
  if (!tokens) return null;
  if (!plan || !conditions?.groupId) return <RestartRide />;
  return <Routes key={JSON.stringify([session, plan, conditions])} session={session} plan={plan} conditions={conditions} groupId={conditions.groupId} />;
}

function Routes({ session, plan, conditions, groupId }: { session: number; plan: RideRoute; conditions: RideConditions; groupId: string }) {
  const router = useRouter();
  // 계정이 바뀌면 앞 계정의 요청을 새 계정으로 보내지 않고, 늦게 온 답도 버린다
  const [partyApi] = useState(() => createPartyApi(api.inSession(session)));
  const live = useLive(() => readRideParty(partyApi, plan, conditions), true);
  const [isStale, setStale] = useState(false);
  const goBack = () => (router.canGoBack() ? router.back() : router.replace(PATHS.route));
  const check = live.seen?.value;

  if (check?.kind !== 'READY' || isStale) {
    const retry = () => {
      setStale(false);
      void live.load();
    };
    return (
      <Screen title="일행 경로" onBack={goBack}>
        <LoadFailure failure={live.failure} busy={live.busy} onRetry={live.load} />
        {check && check.kind !== 'READY' ? <PartyStop block={check} plan={plan} /> : null}
        {isStale ? (
          <>
            <Note title="일행이나 경로가 바뀌었어요">지금 일행과 경로를 다시 불러온 뒤 확인해 주세요.</Note>
            <Button title="다시 불러오기" onPress={retry} />
          </>
        ) : null}
        {live.busy && !check ? <ActivityIndicator color={color.primary} accessibilityLabel="일행을 확인하는 중" /> : null}
      </Screen>
    );
  }

  const openReview: Ride['openReview'] = ({ routePlanId }, route) => {
    const now = live.current()?.value;
    if (!now) return false; // 일행을 다시 읽고 있다. 끝난 뒤 다시 누르면 된다
    const checked = now.kind === 'READY' ? checkRoute(now.party, route) : null;
    if (!checked) {
      setStale(true);
      return false;
    }
    const next = { ...conditions, routePlanId };
    rideFlow(session).review = { plan, conditions: next, checked };
    router.push(confirmHref(plan, next));
    return true;
  };
  const { isRepresentative, participantId, mode } = check.party;
  const isGroupOnly = mode === 'PARTY_ONLY';
  return (
    <RoutesScreen
      api={partyApi} accountId={String(session)} groupId={groupId} myParticipantId={participantId}
      isRepresentative={isRepresentative} isGroupOnly={isGroupOnly} isBeforeRequest onBack={goBack}
      ride={{ detourLimitMinutes: conditions.detourLimitMinutes, isLimitFixed: !isGroupOnly, openReview }}
    />
  );
}
