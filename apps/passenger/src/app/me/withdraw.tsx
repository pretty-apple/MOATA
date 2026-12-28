import { Button, Check, Failure, Field, Note, Screen, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from '../../features/auth/api';

export default function Withdraw() {
  const router = useRouter();
  const back = () => (router.canGoBack() ? router.back() : router.replace('/me'));
  const [reason, setReason] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const { busy, error, run } = useTask();
  const withdraw = () =>
    run(async () => {
      await api.request('POST', '/customer/accounts/me/withdrawals', { body: { is_confirmed: true, reason: reason.trim() || null } });
      await api.setTokens(null);
    });
  return (
    <Screen
      title="회원 탈퇴" onBack={busy ? undefined : back}
      footer={
        <>
          <Button kind="soft" title="계속 이용하기" disabled={busy} onPress={back} />
          <Button title="탈퇴하기" busy={busy} disabled={!confirmed} onPress={withdraw} />
        </>
      }>
      <Note title="탈퇴하면 되돌릴 수 없어요.">아이디와 카카오 연결은 지워지고, 운행과 결제 이력은 남아요.</Note>
      <Field label="탈퇴하는 이유 (선택)" value={reason} onChangeText={setReason} maxLength={500} />
      <Check label="안내를 읽었고 탈퇴에 동의합니다." checked={confirmed} onChange={setConfirmed} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
