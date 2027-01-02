import { Button, Check, Failure, Field, Note, Screen, deviceName, useTask, type Tokens } from '@moata/shared';
import { Redirect, useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from '../features/auth/api';
import { useSignup } from '../features/auth/signup';

export default function Link() {
  const router = useRouter();
  const back = () => (router.canGoBack() ? router.back() : router.replace('/'));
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
        await api.request('DELETE', '/customer/auth/sessions/current', { accessToken }).catch(() => {});
        throw e;
      }
      router.dismissTo('/');
      await api.setTokens(session);
      restart();
    });

  return (
    <Screen
      label="카카오 계정 연결" title="기존 계정 연결" subtitle="이미 만든 모아타 계정에 카카오를 연결해요." onBack={busy ? undefined : back}
      footer={
        <>
          <Button title="로그인하고 연결하기" busy={busy} disabled={!loginId.trim() || !password || !agreed} onPress={link} />
          <Button kind="outline" title="연결하지 않고 돌아가기" disabled={busy} onPress={back} />
        </>
      }>
      <Note title="기존 계정으로 로그인해 주세요.">확인한 계정에만 카카오를 연결할 수 있어요.</Note>
      <Field label="모아타 아이디" icon="user" value={loginId} onChangeText={setLoginId} autoComplete="username" />
      <Field label="비밀번호" icon="lock" value={password} onChangeText={setPassword} secureTextEntry autoComplete="current-password" />
      <Check label="이 계정에 카카오 로그인을 연결합니다." checked={agreed} onChange={setAgreed} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
