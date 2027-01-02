import { useLocalSearchParams, useRouter } from 'expo-router';
import { useState } from 'react';

import { api, useSession } from '../../features/auth/api';
import { LoginFirst } from '../../features/entry/login-first';
import { createPartyApi } from '../../features/party/api';
import { InvitationScreen, partyMemory } from '../../features/party/invitations';

export default function InvitationEntry() {
  const { invitationId } = useLocalSearchParams<{ invitationId: string }>();
  return (
    <LoginFirst type="INVITATION" id={invitationId}>
      <Received invitationId={invitationId} />
    </LoginFirst>
  );
}

function Received({ invitationId }: { invitationId: string }) {
  const router = useRouter();
  const { session } = useSession();
  const [party] = useState(() => createPartyApi(api.inSession(session)));
  const [memory] = useState(() => partyMemory(session));
  return (
    <InvitationScreen
      api={party} memory={memory} invitationId={invitationId} onParty={() => router.replace('/me/party')}
      onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))}
    />
  );
}
