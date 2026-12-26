import { Button, Failure, Field, Note, Screen, deviceName, useTask, type Tokens } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from './api';

export function Login() {
  const router = useRouter();
  const [phone, setPhone] = useState('');
  const [password, setPassword] = useState('');
  const { busy, error, run } = useTask();
  const number = phone.replace(/[^0-9]/g, '');

  const logIn = () =>
    run(async () => {
      const body = { phone: number, password, device_name: deviceName };
      await api.setTokens(await api.request<Tokens>('POST', '/driver/auth/sessions', { auth: false, body }));
    });

  return (
    <Screen
      label="기사 계정"
      footer={
        <>
          <Button title="로그인" busy={busy} disabled={!number || !password} onPress={logIn} />
          <Button kind="kakao" title="카카오로 시작하기" onPress={() => router.push('/kakao')} />
          <Button kind="plain" title="기사 회원가입" onPress={() => router.push('/signup')} />
          <Button kind="plain" title="비밀번호를 잊었어요" onPress={() => router.push('/password')} />
        </>
      }>
      <Note title="기사님, 반가워요">등록된 기사 계정이나 카카오로 로그인하세요. 처음이라면 카카오로 시작하거나 기사 회원가입을 선택하세요.</Note>
      <Field label="휴대폰 번호" value={phone} onChangeText={setPhone} maxLength={13} keyboardType="phone-pad" autoComplete="username" />
      <Field label="비밀번호" value={password} onChangeText={setPassword} secureTextEntry autoComplete="current-password" onSubmitEditing={logIn} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
