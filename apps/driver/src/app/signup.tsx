import { Button, Check, Failure, Field, Screen, useIdempotencyKey, useTask, type Tokens } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from '../features/auth/api';

export default function Signup() {
  const router = useRouter();
  const [name, setName] = useState('');
  const [phone, setPhone] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [agreed, setAgreed] = useState(false);
  const keyFor = useIdempotencyKey();
  const { busy, error, run } = useTask();
  const number = phone.replace(/[^0-9]/g, '');
  const validPhone = /^010[0-9]{8}$/.test(number);

  const signUp = () =>
    run(async () => {
      const body = { name: name.trim(), phone: number, password, password_confirm: confirm, terms: [{ terms_code: 'SERVICE', terms_version: '1.0', is_agreed: agreed }] };
      await api.setTokens(await api.request<Tokens>('POST', '/driver/accounts', { auth: false, body, idempotencyKey: keyFor(body) }));
    });

  return (
    <Screen
      label="기사 회원가입" title="기사 정보를 입력해 주세요" subtitle="자격과 차량은 가입한 뒤에 등록해요." onBack={() => router.dismissTo('/')}
      footer={<Button title="가입하기" busy={busy} disabled={!name.trim() || !validPhone || password.length < 8 || password !== confirm || !agreed} onPress={signUp} />}>
      <Field label="이름" value={name} onChangeText={setName} maxLength={50} autoComplete="name" />
      <Field
        label="휴대폰 번호" value={phone} onChangeText={setPhone} maxLength={13} keyboardType="phone-pad" autoComplete="tel"
        hint={number.length >= 11 && !validPhone ? '010으로 시작하는 번호를 써 주세요.' : ''}
      />
      <Field
        label="비밀번호" value={password} onChangeText={setPassword} maxLength={64} secureTextEntry autoComplete="new-password"
        hint={password && password.length < 8 ? '8자 이상 써 주세요.' : ''}
      />
      <Field
        label="비밀번호 확인" value={confirm} onChangeText={setConfirm} maxLength={64} secureTextEntry autoComplete="new-password"
        hint={confirm ? (confirm === password ? '비밀번호가 일치해요.' : '비밀번호가 달라요.') : ''} ok={confirm === password}
      />
      <Check label="서비스 이용약관 동의 (필수)" checked={agreed} onChange={setAgreed} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
