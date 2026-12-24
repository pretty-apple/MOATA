import { Button, Check, Failure, Field, Note, Screen, deviceName, useTask, type Tokens } from '@moata/shared';
import { Redirect, useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from '../features/auth/api';
import { useSignup } from '../features/auth/signup';

export default function Link() {
  const router = useRouter();
  const { draft, restart } = useSignup();
  const [loginId, setLoginId] = useState('');
  const [password, setPassword] = useState('');
  const [agreed, setAgreed] = useState(false);
  const { busy, error, run } = useTask();
  if (!draft.kakaoTicket) return <Redirect href="/" />;

  const link = () =>
    run(async () => {
      const session = await api.request<Tokens>('POST', '/customer/auth/sessions', {
        auth: false, body: { login_id: loginId.trim(), password, device_name: deviceName } });
      const accessToken = session.access_token;
      try {
        await api.request('POST', '/customer/auth/social-links', { accessToken, body: { kakao_ticket: draft.kakaoTicket, is_agreed: agreed } });
      } catch (e) {
        await api.request('DELETE', '/customer/auth/sessions/current', { accessToken }).catch(() => {}); // 쓰지 않을 로그인을 남기지 않는다
        throw e;
      }
      await api.setTokens(session);
      restart();
    });
  const leave = () => {
    restart();
    router.dismissTo('/');
  };

  return (
    <Screen
      label="카카오 계정 연결" title="기존 계정 연결" subtitle="이 휴대폰 번호로 가입한 모아타 계정이 있어요." onBack={leave}
      footer={
        <>
          <Button title="로그인하고 연결하기" busy={busy} disabled={!loginId.trim() || !password || !agreed} onPress={link} />
          <Button kind="soft" title="연결하지 않고 돌아가기" onPress={leave} />
        </>
      }>
      <Note title="기존 계정으로 로그인해 주세요.">확인한 계정에만 카카오를 연결할 수 있어요.</Note>
      <Field label="모아타 아이디" value={loginId} onChangeText={setLoginId} autoComplete="username" />
      <Field label="비밀번호" value={password} onChangeText={setPassword} secureTextEntry autoComplete="current-password" />
      <Check label="이 계정에 카카오 로그인을 연결합니다." checked={agreed} onChange={setAgreed} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
