import { Button, Failure, Note, Screen, useTask } from '@moata/shared';

import { api, useSession } from '../features/auth/api';
import { Login } from '../features/auth/login';

// 로그인 여부가 바뀌면 이 화면으로 돌아온다 (_layout.tsx). 자격·차량 등록과 영업 화면은 아직 없다. 만들 때 이 화면을 바꾼다
export default function Home() {
  const { tokens } = useSession();
  const { busy, error, run } = useTask();
  if (!tokens) return <Login />;
  const logOut = () =>
    run(async () => {
      await api.request('DELETE', '/driver/auth/sessions/current');
      await api.setTokens(null);
    });
  return (
    <Screen
      label="기사 계정" title="로그인했어요"
      footer={
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="로그아웃" busy={busy} onPress={logOut} />
        </>
      }>
      {tokens.approval_status === 'APPROVED' ? (
        <Note title="심사를 통과했어요.">영업 화면을 준비하고 있어요.</Note>
      ) : (
        <Note title="자격과 차량을 등록하고 승인받으면 배차를 받을 수 있어요.">등록 화면을 준비하고 있어요.</Note>
      )}
    </Screen>
  );
}
