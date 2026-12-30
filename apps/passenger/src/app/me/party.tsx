import { Redirect, useLocalSearchParams, useRouter } from 'expo-router';
import { useState } from 'react';

import { api, useSession } from '../../features/auth/api';
import { createPartyApi } from '../../features/party/api';
import { PartyScreen, partyMemory } from '../../features/party/invitations';
import { rideFlow } from '../../features/ride-request/api';

// 주소가 따로 있는 화면은 _layout의 로그인 구분에 없어 여기서 막는다. 로그인이 바뀌면 화면을 새로 만든다
export default function PartyRoute() {
  const { ready, tokens, session } = useSession();
  if (!ready) return null;
  if (!tokens) return <Redirect href="/" />;
  return <Party key={session} session={session} />;
}

function Party({ session }: { session: number }) {
  const router = useRouter();
  const [party] = useState(() => createPartyApi(api.inSession(session)));
  const [memory] = useState(() => partyMemory(session));
  // 신청하다가 온 때만 그 위치로 시작한다. 내 정보에서 열면 늘 빈 화면이다
  const { from } = useLocalSearchParams<{ from?: string }>();
  const [start] = useState(() => (from === 'ride' ? rideFlow(session).start : null));
  return <PartyScreen api={party} memory={memory} start={start} onBack={() => (router.canGoBack() ? router.back() : router.replace('/me'))} />;
}
