import { Button, Failure, Field, passwordHint, Screen, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from '../../features/auth/api';
import { useSignup } from '../../features/auth/signup';

export default function Account() {
  const router = useRouter();
  const { draft, update } = useSignup();
  const [checked, setChecked] = useState<{ id: string; free: boolean } | null>(null);
  const { busy, error, run } = useTask();
  const { loginId, password, confirm } = draft;

  const validId = /^[a-z0-9_]{4,20}$/.test(loginId);
  const weak = passwordHint(password, loginId);
  const known = checked?.id === loginId ? checked : null;
  const hint = known ? (known.free ? '사용할 수 있는 아이디예요.' : '이미 쓰고 있는 아이디예요.') : loginId && !validId ? '영어 소문자, 숫자, 밑줄(_)로 4~20자를 써 주세요.' : '';

  async function isFree() {
    const { is_available } = await api.request<{ is_available: boolean }>('GET', `/customer/accounts/login-id-availability?login_id=${loginId}`, { auth: false });
    setChecked({ id: loginId, free: is_available });
    return is_available;
  }
  const next = () => run(async () => (await isFree()) && router.push('/signup/profile'));

  return (
    <Screen
      label="회원가입 1 / 3" title="아이디와 비밀번호" progress={1 / 3} onBack={() => router.dismissTo('/')}
      footer={<Button title="기본 정보 입력하기" busy={busy} disabled={!validId || password.length < 8 || !!weak || password !== confirm} onPress={next} />}>
      <Field
        label="아이디" icon="user" value={loginId} onChangeText={(text) => update({ loginId: text.trim().toLowerCase() })} maxLength={20} autoComplete="username-new" hint={hint} ok={known?.free}
        right={<Button small kind="soft" title="중복 확인" disabled={!validId || busy} onPress={() => run(isFree)} />}
      />
      <Field
        label="비밀번호" icon="lock" value={password} onChangeText={(text) => update({ password: text })} maxLength={64} secureTextEntry autoComplete="new-password"
        hint={weak}
      />
      <Field
        label="비밀번호 확인" icon="lock" value={confirm} onChangeText={(text) => update({ confirm: text })} maxLength={64} secureTextEntry autoComplete="new-password"
        hint={confirm ? (confirm === password ? '비밀번호가 일치해요.' : '비밀번호가 달라요.') : ''} ok={confirm === password}
      />
      <Failure>{error}</Failure>
    </Screen>
  );
}
