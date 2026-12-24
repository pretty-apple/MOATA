import { Button, Check, digits, Failure, Field, passwordHint, PhoneFields, Screen, useIdempotencyKey, usePhoneCheck, useTask, type Tokens } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from '../features/auth/api';

const TERMS = [
  ['SERVICE', '서비스 이용약관 동의 (필수)'],
  ['PRIVACY', '개인정보 수집 및 이용 동의 (필수)'],
] as const;

export default function Signup() {
  const router = useRouter();
  const [name, setName] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [agreed, setAgreed] = useState({ SERVICE: false, PRIVACY: false });
  const phone = usePhoneCheck(api, 'SIGNUP');
  const weak = passwordHint(password, digits(phone.phone));
  const keyFor = useIdempotencyKey();
  const { busy, error, run } = useTask();

  const signUp = () =>
    run(async () => {
      const tokens = await phone.check((proved) => {
        const terms = TERMS.map(([code]) => ({ terms_code: code, terms_version: '1.0', is_agreed: agreed[code] }));
        const body = { name: name.trim(), ...proved, password, password_confirm: confirm, terms };
        return api.request<Tokens>('POST', '/driver/accounts', { auth: false, body, idempotencyKey: keyFor(body) });
      });
      await api.setTokens(tokens);
    });

  return (
    <Screen
      label="회원가입 1 / 3" title="기사 정보를 입력해 주세요" subtitle="다음 단계에서 자격번호, 얼굴 사진, 서류 3장을 등록해요. 승인되면 앱을 쓸 수 있어요."
      progress={1 / 3} onBack={() => router.dismissTo('/')}
      footer={
        <Button title="인증하고 계속하기" busy={busy} disabled={!name.trim() || !phone.ready || password.length < 8 || !!weak || password !== confirm || !agreed.SERVICE || !agreed.PRIVACY} onPress={signUp} />
      }>
      <Field label="이름" value={name} onChangeText={setName} maxLength={50} autoComplete="name" />
      <Field
        label="비밀번호" value={password} onChangeText={setPassword} maxLength={64} secureTextEntry autoComplete="new-password"
        hint={weak}
      />
      <Field
        label="비밀번호 확인" value={confirm} onChangeText={setConfirm} maxLength={64} secureTextEntry autoComplete="new-password"
        hint={confirm ? (confirm === password ? '비밀번호가 일치해요.' : '비밀번호가 달라요.') : ''} ok={confirm === password}
      />
      {TERMS.map(([code, label]) => (
        <Check key={code} label={label} checked={agreed[code]} onChange={(on) => setAgreed((now) => ({ ...now, [code]: on }))} />
      ))}
      <PhoneFields form={phone} busy={busy} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
