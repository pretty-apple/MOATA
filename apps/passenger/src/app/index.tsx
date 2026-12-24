import { Button, Note, Screen } from '@moata/shared';
import { useRouter } from 'expo-router';

import { useSession } from '../features/auth/api';
import { Login } from '../features/auth/login';

export default function Home() {
  const router = useRouter();
  const { tokens } = useSession();
  if (!tokens) return <Login />;
  return (
    <Screen title="로그인했어요" footer={<Button kind="soft" title="내 정보" onPress={() => router.push('/me')} />}>
      <Note title="동승 신청 화면을 준비하고 있어요." />
    </Screen>
  );
}
