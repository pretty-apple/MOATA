import { Button, Check, Failure, Field, Note, Screen, deviceName, digits, phoneInput, useTask, type Tokens } from '@moata/shared';
import { useState } from 'react';

import { api } from './api';

export function Link({ ticket, phone: known, onBack }: { ticket: string; phone: string; onBack: () => void }) {
  const [phone, setPhone] = useState(phoneInput(known));
  const [password, setPassword] = useState('');
  const [agreed, setAgreed] = useState(false);
  const { busy, error, run } = useTask();

  const link = () =>
    run(async () => {
      const session = await api.request<Tokens>('POST', '/driver/auth/sessions', {
        auth: false, body: { phone: digits(phone), password, device_name: deviceName } });
      const accessToken = session.access_token;
      try {
        await api.request('POST', '/driver/auth/social-links', { accessToken, body: { kakao_ticket: ticket, is_agreed: agreed } });
      } catch (e) {
        await api.request('DELETE', '/driver/auth/sessions/current', { accessToken }).catch(() => {});
        throw e;
      }
      await api.setTokens(session);
    });

  return (
    <Screen
      label="카카오 계정 연결" title="기존 기사 계정 연결" subtitle="이미 가입한 기사 계정에 카카오를 연결해요." onBack={busy ? undefined : onBack}
      footer={
        <>
          <Button title="로그인하고 연결하기" busy={busy} disabled={!digits(phone) || !password || !agreed} onPress={link} />
          <Button kind="soft" title="연결하지 않고 돌아가기" disabled={busy} onPress={onBack} />
        </>
      }>
      <Note title="기존 계정으로 로그인해 주세요.">비밀번호를 잊었다면 로그인 화면에서 다시 정한 뒤 연결해 주세요.</Note>
      <Field label="휴대폰 번호" value={phone} onChangeText={(text) => setPhone(phoneInput(text))} keyboardType="phone-pad" autoComplete="username" />
      <Field label="비밀번호" value={password} onChangeText={setPassword} secureTextEntry autoComplete="current-password" />
      <Check label="이 계정에 카카오 로그인을 연결합니다." checked={agreed} onChange={setAgreed} />
      <Failure>{error}</Failure>
    </Screen>
  );
}
