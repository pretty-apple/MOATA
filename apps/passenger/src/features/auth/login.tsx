import { Button, Failure, Field, Screen, color, deviceName, useTask, type Tokens, Text } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';
import { StyleSheet } from 'react-native';

import { api } from './api';
import { useSignup } from './signup';

export function Login() {
  const router = useRouter();
  const { restart } = useSignup();
  const [loginId, setLoginId] = useState('');
  const [password, setPassword] = useState('');
  const { busy, error, run } = useTask();

  const logIn = () =>
    run(async () => {
      const body = { login_id: loginId.trim(), password, device_name: deviceName };
      await api.setTokens(await api.request<Tokens>('POST', '/customer/auth/sessions', { auth: false, body }));
    });

  return (
    <Screen label="승객 로그인" title="모아타에 로그인" subtitle="아이디 또는 연결한 카카오 계정으로 로그인하세요.">
      <Field label="아이디" value={loginId} onChangeText={setLoginId} autoComplete="username" />
      <Field label="비밀번호" value={password} onChangeText={setPassword} secureTextEntry autoComplete="current-password" onSubmitEditing={() => loginId.trim() && password && logIn()} />
      <Failure>{error}</Failure>
      <Button title="로그인" busy={busy} disabled={!loginId.trim() || !password} onPress={logIn} />
      <Button kind="plain" title="아이디·비밀번호 찾기" onPress={() => router.push('/recover')} />
      <Text style={styles.small}>또는</Text>
      <Button kind="kakao" title="카카오로 시작하기" onPress={() => router.push('/kakao')} />
      <Button kind="soft" title="일반 회원가입" onPress={() => { restart(); router.push('/signup'); }} />
      <Text style={styles.small}>카카오로 시작하면 아이디와 비밀번호를 만들지 않아도 돼요.</Text>
    </Screen>
  );
}

const styles = StyleSheet.create({ small: { textAlign: 'center', fontSize: 12, color: color.sub } });
