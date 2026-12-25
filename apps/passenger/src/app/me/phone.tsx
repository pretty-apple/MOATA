import { Button, Failure, PhoneFields, Screen, usePhoneCheck, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';

import { api } from '../../features/auth/api';

export default function ChangePhone() {
  const router = useRouter();
  const back = () => (router.canGoBack() ? router.back() : router.replace('/me'));
  const form = usePhoneCheck(api, 'PHONE_CHANGE');
  const { busy, error, run } = useTask();
  const change = () =>
    run(async () => {
      await form.check((body) => api.request('PATCH', '/customer/accounts/me', { body }));
      back();
    });
  return (
    <Screen
      title="휴대폰 번호 인증" subtitle="사용할 번호로 받은 인증번호 6자리를 입력하세요." onBack={back}
      footer={<Button title="인증하고 저장하기" busy={busy} disabled={!form.ready} onPress={change} />}>
      <PhoneFields form={form} busy={busy} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
