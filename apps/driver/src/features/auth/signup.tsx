import { ApiError, Button, digits, Failure, Field, passwordHint, PhoneFields, phoneInput, Rows, Screen, useIdempotencyKey, usePhoneCheck, useTask, type Tokens } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from './api';
import { TermRow } from './terms';

const TERMS = [
  ['SERVICE', '서비스 이용약관 동의 (필수)'],
  ['PRIVACY', '개인정보 수집 및 이용 동의 (필수)'],
  ['LOCATION', '위치정보 수집 및 이용 동의 (필수)'],
] as const;

type Kakao = { ticket: string; name: string | null; phone: string | null; onLink: () => void };

export function Signup({ kakao }: { kakao?: Kakao }) {
  const router = useRouter();
  const [name, setName] = useState(kakao?.name ?? '');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [agreed, setAgreed] = useState({ SERVICE: false, PRIVACY: false, LOCATION: false });
  const phone = usePhoneCheck(api, 'SIGNUP');
  const number = digits(phone.phone);
  const weak = passwordHint(password, number.length === 11 ? number : '');
  const keyFor = useIdempotencyKey();
  const { busy, error, run } = useTask();

  const create = (proved?: { phone: string; proof: string }) => {
    const terms = TERMS.map(([code]) => ({ terms_code: code, terms_version: '1.0', is_agreed: agreed[code] }));
    const login = kakao ? { kakao_ticket: kakao.ticket } : { password, password_confirm: confirm };
    const body = { name: name.trim(), ...proved, ...login, terms };
    return api.request<Tokens>('POST', '/driver/accounts', { auth: false, body, idempotencyKey: keyFor(body) });
  };
  const signUp = () =>
    run(async () => {
      try {
        await api.setTokens(await (kakao?.phone ? create() : phone.check(create)));
      } catch (e) {
        if (kakao && e instanceof ApiError && e.code === 'PHONE_ALREADY_REGISTERED') return kakao.onLink();
        throw e;
      }
    });
  const passwordReady = !!kakao || (password.length >= 8 && !weak && password === confirm);
  const phoneReady = !!kakao?.phone || phone.ready;

  return (
    <Screen
      label={kakao ? '카카오로 가입 1 / 3' : '회원가입 1 / 3'} title="기사 정보를 입력해 주세요" subtitle="다음 단계에서 자격번호, 얼굴 사진, 서류 3장을 등록해요. 승인되면 앱을 쓸 수 있어요."
      progress={1 / 3} onBack={() => router.dismissTo('/')}
      footer={
        <>
          <Button title={kakao?.phone ? '가입하고 계속하기' : '인증하고 계속하기'} busy={busy} disabled={!name.trim() || !phoneReady || !passwordReady || !agreed.SERVICE || !agreed.PRIVACY || !agreed.LOCATION} onPress={signUp} />
          {kakao ? <Button kind="outline" title="이미 기사 계정이 있어요" disabled={busy} onPress={kakao.onLink} /> : null}
        </>
      }>
      <Field label="이름" icon="user" value={name} onChangeText={setName} maxLength={50} autoComplete="name" />
      {kakao ? null : (
        <>
          <Field
            label="비밀번호" icon="lock" value={password} onChangeText={setPassword} maxLength={64} secureTextEntry autoComplete="new-password"
            hint={weak}
          />
          <Field
            label="비밀번호 확인" icon="lock" value={confirm} onChangeText={setConfirm} maxLength={64} secureTextEntry autoComplete="new-password"
            hint={confirm ? (confirm === password ? '비밀번호가 일치해요.' : '비밀번호가 달라요.') : ''} ok={confirm === password}
          />
        </>
      )}
      {TERMS.map(([code, label]) => (
        <TermRow key={code} code={code} label={label} checked={agreed[code]} onChange={(on) => setAgreed((now) => ({ ...now, [code]: on }))} />
      ))}
      {kakao?.phone ? <Rows items={[['휴대폰 번호', phoneInput(kakao.phone)]]} /> : <PhoneFields form={phone} busy={busy} />}
      <Failure>{error}</Failure>
    </Screen>
  );
}
