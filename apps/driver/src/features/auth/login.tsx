import { SumoHost, Button, color, Failure, Field, Screen, deviceName, digits, phoneInput, size, Text, useTask, type Tokens } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';
import { StyleSheet } from 'react-native';

import { api } from './api';

export function Login() {
  const router = useRouter();
  const [phone, setPhone] = useState('');
  const [password, setPassword] = useState('');
  const { busy, error, run } = useTask();
  const number = digits(phone);

  const logIn = () =>
    run(async () => {
      const body = { phone: number, password, device_name: deviceName };
      await api.setTokens(await api.request<Tokens>('POST', '/driver/auth/sessions', { auth: false, body }));
    });

  return (
    <Screen
      label="기사 계정" title="반가워요" subtitle="등록된 기사 계정이나 카카오로 로그인하세요."
      footer={
        <>
          <Text style={styles.small}>처음이라면 카카오로 시작하거나 기사 회원가입을 선택하세요.</Text>
          <Button title="로그인" busy={busy} disabled={!number || !password} onPress={logIn} />
          <Button kind="kakao" icon="talk" title="카카오로 시작하기" onPress={() => router.push('/kakao')} />
          <Button kind="outline" title="기사 회원가입" onPress={() => router.push('/signup')} />
        </>
      }>
      <SumoHost />
      <Field label="휴대폰 번호" icon="phone" value={phone} onChangeText={(text) => setPhone(phoneInput(text))} keyboardType="phone-pad" autoComplete="username" />
      <Field label="비밀번호" icon="lock" value={password} onChangeText={setPassword} secureTextEntry autoComplete="current-password" onSubmitEditing={() => number && password && logIn()} />
      <Failure>{error}</Failure>
      <Button kind="plain" title="비밀번호를 잊었어요" onPress={() => router.push('/password')} />
    </Screen>
  );
}

const styles = StyleSheet.create({ small: { textAlign: 'center', fontSize: size.note, lineHeight: 18, color: color.sub } });
