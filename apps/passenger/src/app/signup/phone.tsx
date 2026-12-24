import { Button, Failure, Screen, useTask } from '@moata/shared';
import { Redirect, useRouter } from 'expo-router';

import { PhoneFields, usePhoneCheck } from '../../features/auth/phone-check';
import { useCreateAccount, useSignup } from '../../features/auth/signup';

export default function Phone() {
  const router = useRouter();
  const { draft } = useSignup();
  const create = useCreateAccount();
  const form = usePhoneCheck('SIGNUP', draft.phone);
  const { busy, error, run } = useTask();
  if (!draft.loginId) return <Redirect href="/signup" />;

  const signUp = () =>
    run(() => form.check((proved) => create({ login_id: draft.loginId, password: draft.password, password_confirm: draft.confirm, ...proved })));

  return (
    <Screen
      label="회원가입 3 / 3" title="휴대폰 인증" subtitle="문자로 받은 인증번호 6자리를 입력하세요." progress={1} onBack={() => router.back()}
      footer={<Button title="인증하고 가입하기" busy={busy} disabled={!form.ready} onPress={signUp} />}>
      <PhoneFields form={form} busy={busy} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
