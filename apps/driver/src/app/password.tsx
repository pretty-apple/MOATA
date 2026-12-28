import { Button, digits, Failure, Field, Note, passwordHint, PhoneFields, Screen, useIdempotencyKey, usePhoneCheck, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from '../features/auth/api';

export default function PasswordReset() {
  const router = useRouter();
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [done, setDone] = useState(false);
  const phone = usePhoneCheck(api, 'PASSWORD_RESET');
  const number = digits(phone.phone);
  const weak = passwordHint(password, number.length === 11 ? number : '');
  const keyFor = useIdempotencyKey();
  const { busy, error, run } = useTask();

  const reset = () =>
    run(async () => {
      await phone.check((proved) => {
        const body = { ...proved, password, password_confirm: confirm };
        return api.request('POST', '/driver/auth/password-resets', { auth: false, body, idempotencyKey: keyFor(body) });
      });
      setDone(true);
    });

  if (done)
    return (
      <Screen title="비밀번호를 바꿨어요" footer={<Button title="로그인하기" onPress={() => router.dismissTo('/')} />}>
        <Note title="다른 기기에서는 로그아웃됐어요.">새 비밀번호로 다시 로그인해 주세요.</Note>
      </Screen>
    );
  return (
    <Screen
      title="비밀번호 재설정" subtitle="가입한 휴대폰 번호를 인증하고 새 비밀번호를 정해 주세요." onBack={() => router.dismissTo('/')}
      footer={<Button title="비밀번호 바꾸기" busy={busy} disabled={!phone.ready || password.length < 8 || !!weak || password !== confirm} onPress={reset} />}>
      <Field
        label="새 비밀번호" value={password} onChangeText={setPassword} maxLength={64} secureTextEntry autoComplete="new-password"
        hint={weak}
      />
      <Field
        label="새 비밀번호 확인" value={confirm} onChangeText={setConfirm} maxLength={64} secureTextEntry autoComplete="new-password"
        hint={confirm ? (confirm === password ? '비밀번호가 일치해요.' : '비밀번호가 달라요.') : ''} ok={confirm === password}
      />
      <PhoneFields form={phone} busy={busy} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
