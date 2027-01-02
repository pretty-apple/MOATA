import { Button, Note, PICTURES, Rows, Screen, Text, color, size, useTask, phoneInput } from '@moata/shared';
import { Redirect, useRouter } from 'expo-router';
import { useEffect } from 'react';
import { BackHandler, Image, StyleSheet, View } from 'react-native';

import { api } from '../../features/auth/api';
import { useSignup } from '../../features/auth/signup';

export default function Done() {
  const router = useRouter();
  const { draft, restart } = useSignup();
  const { busy, run } = useTask();
  useEffect(() => {
    const blocked = BackHandler.addEventListener('hardwareBackPress', () => true);
    return () => blocked.remove();
  }, []);
  if (!draft.tokens) return <Redirect href="/" />;
  return (
    <Screen
      title="가입 완료" subtitle={`${draft.name}님, 이제 모아타를 이용할 수 있어요.`}
      footer={<Button title="홈으로" busy={busy} onPress={() => run(async () => { router.dismissTo('/'); await api.setTokens(draft.tokens); restart(); })} />}>
      <View style={styles.done}>
        <Image source={PICTURES.done} accessible={false} style={styles.mark} />
        <Text style={styles.title}>{draft.phone ? '휴대폰 번호를 확인했어요' : '가입을 마쳤어요'}</Text>
      </View>
      <Rows items={[draft.kakaoTicket ? ['로그인 방법', '카카오', 'user'] : ['아이디', draft.loginId, 'user'], ['휴대폰 번호', phoneInput(draft.phone) || '등록 안 됨', 'phone']]} />
      <Note title={draft.phone ? '이제 택시를 부를 수 있어요.' : '택시를 처음 부르기 전에 휴대폰 번호를 인증해 주세요.'}>동승 조건은 직접 입력한 성별로 확인해요.</Note>
    </Screen>
  );
}

const styles = StyleSheet.create({
  done: { paddingVertical: 28, alignItems: 'center', gap: 16 },
  mark: { width: 60, height: 60 },
  title: { fontSize: size.title, fontWeight: '800', letterSpacing: -0.4, textAlign: 'center', color: color.ink },
});
