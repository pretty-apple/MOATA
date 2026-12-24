import { Button, digits, Failure, Field, Note, passwordHint, PhoneFields, Rows, Screen, useIdempotencyKey, usePhoneCheck, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from '../features/auth/api';

type Account = { login_id: string | null; is_kakao_linked: boolean };

export default function Recover() {
  const router = useRouter();
  const [account, setAccount] = useState<Account | null>(null);
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [done, setDone] = useState(false);
  const phone = usePhoneCheck(api, 'PASSWORD_RESET');
  const keyFor = useIdempotencyKey();
  const { busy, error, run } = useTask();
  const toLogin = () => router.dismissTo('/');
  const hint = passwordHint(password, account?.login_id ?? '', digits(phone.phone));

  const find = () => run(async () => setAccount(await phone.check((body) => api.request<Account>('POST', '/customer/auth/login-id-lookups', { auth: false, body }))));
  const reset = () =>
    run(async () => {
      try {
        await phone.check((proved) => {
          const body = { ...proved, password, password_confirm: confirm };
          return api.request('POST', '/customer/auth/password-resets', { auth: false, body, idempotencyKey: keyFor(body) });
        });
      } catch (e) {
        if (e instanceof Error && 'code' in e && e.code === 'INVALID_PHONE_PROOF') setAccount(null);
        throw e;
      }
      setDone(true);
    });

  if (done)
    return (
      <Screen title="비밀번호를 바꿨어요" footer={<Button title="로그인하기" onPress={toLogin} />}>
        <Rows items={[['아이디', account?.login_id ?? '']]} />
        <Note title="다른 기기에서는 로그아웃됐어요.">새 비밀번호로 다시 로그인해 주세요.</Note>
      </Screen>
    );
  if (!account)
    return (
      <Screen
        title="아이디·비밀번호 찾기" subtitle="가입할 때 쓴 휴대폰 번호를 인증해 주세요." onBack={toLogin}
        footer={<Button title="확인" busy={busy} disabled={!phone.ready} onPress={find} />}>
        <PhoneFields form={phone} busy={busy} />
        <Failure>{error}</Failure>
      </Screen>
    );
  if (!account.login_id)
    return (
      <Screen title="카카오로 가입했어요" onBack={toLogin} footer={<Button title="로그인하러 가기" onPress={toLogin} />}>
        <Note title="아이디와 비밀번호가 없는 계정이에요.">로그인 화면에서 카카오로 시작하기를 눌러 주세요.</Note>
      </Screen>
    );
  return (
    <Screen
      title="아이디를 찾았어요" onBack={toLogin}
      footer={
        <>
          <Button title="비밀번호 바꾸기" busy={busy} disabled={password.length < 8 || !!hint || password !== confirm} onPress={reset} />
          <Button kind="soft" title="로그인하러 가기" disabled={busy} onPress={toLogin} />
        </>
      }>
      <Rows items={[['아이디', account.login_id], ...(account.is_kakao_linked ? [['카카오 로그인', '연결됨'] as [string, string]] : [])]} />
      <Note title="비밀번호를 잊었다면 새로 정하세요.">기억난다면 그대로 로그인하면 돼요.</Note>
      <Field label="새 비밀번호" value={password} onChangeText={setPassword} maxLength={64} secureTextEntry autoComplete="new-password" hint={hint} />
      <Field
        label="새 비밀번호 확인" value={confirm} onChangeText={setConfirm} maxLength={64} secureTextEntry autoComplete="new-password"
        hint={confirm ? (confirm === password ? '비밀번호가 일치해요.' : '비밀번호가 달라요.') : ''} ok={confirm === password}
      />
      <Failure>{error}</Failure>
    </Screen>
  );
}
