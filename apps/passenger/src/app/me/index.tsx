import { Button, color, Failure, Field, Note, Rows, Screen, useTask, deviceName, Text } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet } from 'react-native';

import { MainBar } from '../../features/entry/main-bar';
import { api, type Me } from '../../features/auth/api';

type Login = { session_id: string; device_name: string | null; issued_at: string; is_current: boolean };

export default function MyInfo() {
  const router = useRouter();
  const [me, setMe] = useState<Me | null>(null);
  const [logins, setLogins] = useState<Login[]>([]);
  const [typed, setTyped] = useState<string | null>(null);
  const name = typed ?? me?.name ?? '';
  const loading = useTask();
  const saving = useTask();
  const leaving = useTask();

  const load = () =>
    loading.run(async () => {
      const [mine, history] = await Promise.all([
        api.request<Me>('GET', '/customer/accounts/me'),
        api.request<{ items: Login[] }>('GET', '/customer/accounts/me/login-history'),
      ]);
      setMe(mine);
      setLogins(history.items);
    });
  useFocusEffect(useCallback(() => void load(), []));

  const rename = () =>
    saving.run(async () => {
      setMe(await api.request<Me>('PATCH', '/customer/accounts/me', { body: { name: name.trim() } }));
      setTyped(null);
    });
  const logOut = () =>
    leaving.run(async () => {
      await api.request('DELETE', '/customer/auth/sessions/current');
      await api.setTokens(null);
    });

  return (
    <Screen
      title="내 정보" onBack={() => router.dismissTo('/')} bar={<MainBar active="마이" />}
      footer={
        <>
          <Failure>{leaving.error}</Failure>
          <Button kind="soft" title="로그아웃" busy={leaving.busy} onPress={logOut} />
          <Button kind="plain" title="회원 탈퇴" onPress={() => router.push('/me/withdraw')} />
        </>
      }>
      {loading.error ? (
        <>
          <Failure>{loading.error}</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={load} />
        </>
      ) : null}
      {me ? (
        <>
          <Field
            label="이름" value={name} onChangeText={setTyped} maxLength={50}
            right={<Button small kind="soft" title="저장" busy={saving.busy} disabled={!name.trim() || name.trim() === me.name} onPress={rename} />}
          />
          <Failure>{saving.error}</Failure>
          <Rows
            items={[
              ['아이디', me.login_id ?? '카카오로 가입'],
              ['휴대폰 번호', me.phone ?? '등록 안 됨'],
              ['생년월일', me.birth_date.replaceAll('-', '. ')],
              ['성별', me.gender === 'FEMALE' ? '여성' : '남성'],
              ['카카오 연결', me.is_kakao_linked ? '연결됨' : '연결 안 됨'],
              ['미결제 금액', `${me.unpaid_amount_krw.toLocaleString('ko-KR')}원`],
            ]}
          />
          <Button kind="soft" title="이용 내역" onPress={() => router.push('/me/trips')} />
          <Button kind="soft" title="시간 예약" onPress={() => router.push('/me/reservations')} />
          <Button kind="soft" title="요금 결제" onPress={() => router.push('/me/pay')} />
          <Button kind="soft" title="쿠폰·포인트" onPress={() => router.push('/me/benefits')} />
          <Button kind="soft" title={me.phone ? '휴대폰 번호 바꾸기' : '휴대폰 번호 등록하기'} onPress={() => router.push('/me/phone')} />
          <Button kind="soft" title="즐겨찾는 장소" onPress={() => router.push('/me/places')} />
          <Button kind="soft" title="기본 동승 조건" onPress={() => router.push('/me/pool-preferences')} />
          <Button kind="soft" title="일행·초대" onPress={() => router.push('/me/party')} />
          <Button kind="soft" title="알림" onPress={() => router.push('/me/notifications')} />
          <Button kind="soft" title="문의" onPress={() => router.push('/me/support')} />
          <Button kind="soft" title="이용 제한" onPress={() => router.push('/me/restrictions')} />
          <Text accessibilityRole="header" style={styles.heading}>최근 로그인</Text>
          <Rows
            items={logins.map((login) => [
              `${new Date(login.issued_at).toLocaleString('ko-KR')}`,
              `${login.device_name ?? (login.is_current ? deviceName : '알 수 없는 기기')}${login.is_current ? ' (지금)' : ''}`,
            ])}
          />
          {me.login_id ? (
            <Note title="모르는 기기가 있나요?">로그아웃한 뒤 로그인 화면의 아이디·비밀번호 찾기에서 비밀번호를 바꾸세요. 모든 기기에서 로그아웃돼요.</Note>
          ) : null}
        </>
      ) : loading.busy ? (
        <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({ heading: { marginTop: 8, fontSize: 17, fontWeight: '700', color: color.ink } });
