import { SumoHost, Button, Failure, Field, PICTURES, Screen, color, deviceName, size, useTask, type Tokens, Text } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';
import { Image, StyleSheet, View } from 'react-native';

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
    <Screen label="승객 로그인">
      <View style={styles.top}>
        <Image source={PICTURES.symbol} accessible={false} style={styles.symbol} />
        <Text accessibilityRole="header" style={styles.title}>모아타에 로그인</Text>
        <Text style={styles.small}>아이디 또는 연결한 카카오 계정으로 로그인하세요.</Text>
      </View>
      <SumoHost />
      <Field label="아이디" value={loginId} onChangeText={setLoginId} autoComplete="username" />
      <Field label="비밀번호" value={password} onChangeText={setPassword} secureTextEntry autoComplete="current-password" onSubmitEditing={() => loginId.trim() && password && logIn()} />
      <Failure>{error}</Failure>
      <Button title="로그인" busy={busy} disabled={!loginId.trim() || !password} onPress={logIn} />
      <Button kind="plain" title="아이디·비밀번호 찾기" onPress={() => router.push('/recover')} />
      <View style={styles.or}>
        <View style={styles.line} />
        <Text style={styles.small}>또는</Text>
        <View style={styles.line} />
      </View>
      <Button kind="kakao" icon="talk" title="카카오로 시작하기" onPress={() => router.push('/kakao')} />
      <Button kind="outline" title="일반 회원가입" onPress={() => { restart(); router.push('/signup'); }} />
      <Text style={styles.small}>카카오로 시작하면 아이디와 비밀번호를 만들지 않아도 돼요.</Text>
    </Screen>
  );
}

const styles = StyleSheet.create({
  top: { alignItems: 'center', gap: 8 },
  symbol: { width: 140, height: 114, marginBottom: 16 },
  title: { fontSize: size.title, fontWeight: '800', letterSpacing: -0.4, color: color.ink },
  small: { textAlign: 'center', fontSize: size.note, lineHeight: 18, color: color.sub },
  or: { flexDirection: 'row', alignItems: 'center', gap: 10 },
  line: { flex: 1, height: 1, backgroundColor: color.line },
});
