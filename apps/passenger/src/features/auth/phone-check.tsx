import { ApiError, Button, Failure, Field, Note, Theme, color, useTask } from '@moata/shared';
import { useContext, useEffect, useRef, useState } from 'react';
import { StyleSheet, Text, TextInput, View } from 'react-native';

import { api } from './api';
import { digits, phoneInput } from './format';

type Sent = { id: string; phone: string; expiresAt: number; resendAt: number };

/** 문자 인증. check()는 번호와 증표를 주고, 이미 확인한 번호면 다시 묻지 않는다. */
export function usePhoneCheck(purpose: 'SIGNUP' | 'PHONE_CHANGE', initialPhone = '') {
  const [phone, setPhone] = useState(phoneInput(initialPhone));
  const [code, setCode] = useState('');
  const [sent, setSent] = useState<Sent | null>(null);
  const [now, setNow] = useState(Date.now());
  const proved = useRef<{ phone: string; proof: string } | null>(null);
  const sending = useTask();

  useEffect(() => {
    if (!sent) return;
    const timer = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(timer);
  }, [sent]);

  const send = () =>
    sending.run(async () => {
      const number = digits(phone);
      const data = await api.request<{ verification_id: string; expires_in_seconds: number; resend_after_seconds: number }>(
        'POST', '/customer/phone-verifications', { auth: purpose !== 'SIGNUP', body: { phone: number, purpose } });
      proved.current = null;
      setCode('');
      setNow(Date.now());
      setSent({ id: data.verification_id, phone: number, expiresAt: Date.now() + data.expires_in_seconds * 1000, resendAt: Date.now() + data.resend_after_seconds * 1000 });
    });

  /** use가 증표를 거절하면(시간이 지났거나 이미 씀) 버리고 다시 인증하게 한다. */
  async function check<T>(use: (proof: { phone: string; proof: string }) => Promise<T>): Promise<T> {
    if (!proved.current) {
      const { proof } = await api.request<{ proof: string }>('POST', `/customer/phone-verifications/${sent!.id}/verify`, { auth: false, body: { code } });
      proved.current = { phone: sent!.phone, proof };
    }
    try {
      return await use(proved.current);
    } catch (e) {
      if (e instanceof ApiError && e.code === 'INVALID_PHONE_PROOF') {
        proved.current = null;
        setSent(null);
        setCode('');
      }
      throw e;
    }
  }

  function changePhone(text: string) {
    setPhone(phoneInput(text));
    proved.current = null;
    setSent(null); // 번호를 바꾸면 이전 번호로 받은 인증번호는 쓸 수 없다
    setCode('');
  }

  return { phone, changePhone, code, setCode, sent, now, sending, send, check, ready: !!sent && code.length === 6 };
}

export function PhoneFields({ form }: { form: ReturnType<typeof usePhoneCheck> }) {
  const theme = useContext(Theme);
  const { sent, now, sending } = form;
  const left = sent ? Math.max(0, Math.ceil((sent.expiresAt - now) / 1000)) : 0;
  const wait = sent ? Math.max(0, Math.ceil((sent.resendAt - now) / 1000)) : 0;
  return (
    <>
      <Field
        label="휴대폰 번호" value={form.phone} onChangeText={form.changePhone} editable={!sending.busy} keyboardType="phone-pad" autoComplete="tel" placeholder="010 1234 5678"
        right={sent ? null : <Button small kind="soft" title="문자 받기" busy={sending.busy} disabled={digits(form.phone).length !== 11} onPress={form.send} />}
      />
      <Failure>{sending.error}</Failure>
      {sent ? (
        <View>
          <View style={styles.between}>
            <Text style={styles.label}>인증번호</Text>
            <Text style={[styles.left, { color: left ? theme.primary : color.bad }]}>
              {left ? `남은 시간 ${String(Math.floor(left / 60)).padStart(2, '0')}:${String(left % 60).padStart(2, '0')}` : '시간이 지났어요'}
            </Text>
          </View>
          <View style={styles.boxes}>
            {[0, 1, 2, 3, 4, 5].map((i) => (
              <View key={i} style={[styles.box, { borderColor: i === form.code.length ? theme.primary : color.line }]}>
                <Text style={styles.digit}>{form.code[i] ?? ''}</Text>
              </View>
            ))}
            {/* 문자 자동 채우기가 되도록 칸 6개 위에 투명한 입력란 하나를 얹는다 */}
            <TextInput
              accessibilityLabel="인증번호 6자리" value={form.code} onChangeText={(text) => form.setCode(digits(text).slice(0, 6))}
              keyboardType="number-pad" autoComplete="sms-otp" textContentType="oneTimeCode" autoFocus caretHidden style={styles.code}
            />
          </View>
          <View style={[styles.between, styles.resend]}>
            <Text style={styles.sub}>문자가 오지 않았나요?</Text>
            <Button small kind="soft" title={wait ? `${wait}초 뒤 다시 받기` : '다시 받기'} busy={sending.busy} disabled={wait > 0} onPress={form.send} />
          </View>
        </View>
      ) : null}
      <Note title="30초 뒤 다시 받으면 이전 번호는 쓸 수 없어요.">인증번호를 5번 틀리면 새 번호를 요청하세요.</Note>
    </>
  );
}

const styles = StyleSheet.create({
  between: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' },
  label: { fontSize: 14, fontWeight: '600', color: color.ink },
  left: { fontSize: 13, fontWeight: '700' },
  boxes: { marginTop: 10, flexDirection: 'row', gap: 8 },
  box: { flex: 1, height: 56, borderWidth: 1, borderRadius: 11, alignItems: 'center', justifyContent: 'center' },
  digit: { fontSize: 20, fontWeight: '700', color: color.ink },
  code: { position: 'absolute', top: 0, right: 0, bottom: 0, left: 0, opacity: 0.02, fontSize: 16 },
  resend: { marginTop: 12 },
  sub: { fontSize: 13, color: color.sub },
});
