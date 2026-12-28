import { Note, Screen } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';

import { LoginFirst } from '../../features/entry/login-first';

export default function InvitationEntry() {
  const router = useRouter();
  const { invitationId } = useLocalSearchParams<{ invitationId: string }>();
  return (
    <LoginFirst type="INVITATION" id={invitationId}>
      <Screen title="받은 초대" onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))}>
        <Note title="초대 화면을 준비하고 있어요." />
      </Screen>
    </LoginFirst>
  );
}
