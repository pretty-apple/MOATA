import { ApiError, Button, Failure, Screen, useIdempotencyKey, useTask, type Tokens } from '@moata/shared';
import { Redirect, useRouter } from 'expo-router';

import { api } from '../../features/auth/api';
import { isoDate } from '../../features/auth/format';
import { PhoneFields, usePhoneCheck } from '../../features/auth/phone-check';
import { useSignup } from '../../features/auth/signup';

const TERMS_VERSION = '1.0';

export default function Phone() {
  const router = useRouter();
  const { draft, update } = useSignup();
  const form = usePhoneCheck('SIGNUP', draft.phone);
  const keyFor = useIdempotencyKey();
  const { busy, error, run } = useTask();
  if (!draft.loginId) return <Redirect href="/signup" />;

  const signUp = () =>
    run(() =>
      form.check(async (proved) => {
        const body = {
          login_id: draft.loginId, password: draft.password, password_confirm: draft.confirm, name: draft.name.trim(), gender: draft.gender, birth_date: isoDate(draft.birth),
          ...proved, kakao_ticket: draft.kakaoTicket,
          terms: Object.entries(draft.terms).map(([terms_code, is_agreed]) => ({ terms_code, terms_version: TERMS_VERSION, is_agreed })),
        };
        try {
          const tokens = await api.request<Tokens>('POST', '/customer/accounts', { auth: false, body, idempotencyKey: keyFor(body) });
          update({ tokens, phone: proved.phone, password: '', confirm: '' });
          router.replace('/signup/done');
        } catch (e) {
          // 카카오로 왔는데 이미 가입한 번호면 그 계정에 연결할 수 있다
          if (draft.kakaoTicket && e instanceof ApiError && e.code === 'PHONE_ALREADY_REGISTERED') return router.replace('/link');
          throw e;
        }
      }),
    );

  return (
    <Screen
      label="회원가입 3 / 3" title="휴대폰 인증" subtitle="문자로 받은 인증번호 6자리를 입력하세요." progress={1} onBack={() => router.back()}
      footer={<Button title="인증하고 가입하기" busy={busy} disabled={!form.ready} onPress={signUp} />}>
      <PhoneFields form={form} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
