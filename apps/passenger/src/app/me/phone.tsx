import { Button, Failure, Screen, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';

import { api } from '../../features/auth/api';
import { PhoneFields, usePhoneCheck } from '../../features/auth/phone-check';

export default function ChangePhone() {
  const router = useRouter();
  const form = usePhoneCheck('PHONE_CHANGE');
  const { busy, error, run } = useTask();
  const change = () =>
    run(async () => {
      await form.check((body) => api.request('PATCH', '/customer/accounts/me', { body }));
      router.back();
    });
  return (
    <Screen
      title="휴대폰 번호 바꾸기" subtitle="새 번호로 받은 인증번호 6자리를 입력하세요." onBack={() => router.back()}
      footer={<Button title="번호 바꾸기" busy={busy} disabled={!form.ready} onPress={change} />}>
      <PhoneFields form={form} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
