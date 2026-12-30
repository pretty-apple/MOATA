import { Button, Check, Choices, Failure, Field, Screen, color, size, useTask, birthInput, isoDate, isOldEnough, Text } from '@moata/shared';
import { Redirect, useRouter } from 'expo-router';
import { StyleSheet, View } from 'react-native';

import { useCreateAccount, useSignup } from '../../features/auth/signup';

const TERMS = [
  ['SERVICE', '서비스 이용약관 동의 (필수)'],
  ['PRIVACY', '개인정보 수집 및 이용 동의 (필수)'],
  ['LOCATION', '위치기반 서비스 이용 동의 (필수)'],
  ['MARKETING', '마케팅 정보 수신 동의 (선택)'],
] as const;

const GENDERS = [['FEMALE', '여성'], ['MALE', '남성']] as const;

export default function Profile() {
  const router = useRouter();
  const { draft, update } = useSignup();
  const create = useCreateAccount();
  const { busy, error, run } = useTask();
  const { name, gender, birth, terms, kakaoTicket } = draft;
  if (!draft.loginId && !kakaoTicket) return <Redirect href="/signup" />;
  const born = isoDate(birth);
  const birthHint = birth.length < 12 ? '' : !born ? '생년월일을 확인해 주세요.' : isOldEnough(born) ? '' : '만 14세 이상만 가입할 수 있어요.';
  const ready = !!name.trim() && !!gender && !!born && !birthHint && terms.SERVICE && terms.PRIVACY && terms.LOCATION;

  return (
    <Screen
      label={kakaoTicket ? '카카오로 가입' : '회원가입 2 / 3'} title="기본 정보와 약관" subtitle="동승 조건을 확인할 때 입력한 성별을 사용해요."
      progress={kakaoTicket ? undefined : 2 / 3} onBack={() => (kakaoTicket ? router.dismissTo('/') : router.back())}
      footer={
        kakaoTicket ? (
          <>
            <Button title="가입하기" busy={busy} disabled={!ready} onPress={() => run(() => create({ kakao_ticket: kakaoTicket }))} />
            <Button kind="outline" title="이미 모아타 계정이 있어요" disabled={busy} onPress={() => router.push('/link')} />
          </>
        ) : (
          <Button title="휴대폰 인증하기" disabled={!ready} onPress={() => router.push('/signup/phone')} />
        )
      }>
      <Field label="이름" icon="user" value={name} onChangeText={(text) => update({ name: text })} maxLength={50} autoComplete="name" />
      <View>
        <Text style={styles.label}>성별</Text>
        <Choices label="성별" items={GENDERS} value={gender} onChange={(value) => update({ gender: value })} />
      </View>
      <Field
        label="생년월일" icon="calendar" value={birth} onChangeText={(text) => update({ birth: birthInput(text) })} keyboardType="number-pad" placeholder="2001. 03. 15"
        hint={birthHint}
      />
      <View style={styles.terms}>
        {TERMS.map(([code, label]) => (
          <Check key={code} label={label} checked={terms[code]} onChange={(on) => update({ terms: { ...terms, [code]: on } })} />
        ))}
      </View>
      <Failure>{error}</Failure>
    </Screen>
  );
}

const styles = StyleSheet.create({
  label: { marginBottom: 7, fontSize: size.text, fontWeight: '700', color: color.ink },
  terms: { borderTopWidth: 1, borderTopColor: color.line, paddingTop: 10 },
});
