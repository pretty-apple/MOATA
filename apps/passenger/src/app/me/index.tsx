import { Badge, Button, color, Failure, Heading, Icon, LinkRow, Note, Rows, Screen, size, useTask, deviceName, Text, type IconName } from '@moata/shared';
import { useFocusEffect, useRouter, type Href } from 'expo-router';
import { useCallback, useState, type ReactNode } from 'react';
import { ActivityIndicator, Pressable, StyleSheet, TextInput, View } from 'react-native';

import { MainBar } from '../../features/entry/main-bar';
import { api, type Me } from '../../features/auth/api';

type Login = { session_id: string; device_name: string | null; issued_at: string; is_current: boolean };

type Item = [IconName, string, Href];

const USING: Item[] = [['receipt', '이용 내역', '/me/trips'], ['calendar', '시간 예약', '/me/reservations'], ['card', '요금 결제', '/me/pay'], ['coupon', '쿠폰·포인트', '/me/benefits']];
const settingsOf = (hasPhone: boolean): Item[] => [
  ['phone', hasPhone ? '휴대폰 번호 바꾸기' : '휴대폰 번호 등록하기', '/me/phone'], ['pin', '즐겨찾는 장소', '/me/places'], ['seat', '기본 동승 조건', '/me/pool-preferences'],
  ['people', '일행·초대', '/me/party'], ['bell', '알림', '/me/notifications'], ['headset', '문의', '/me/support'], ['lock', '이용 제한', '/me/restrictions'],
];

export default function MyInfo() {
  const router = useRouter();
  const [me, setMe] = useState<Me | null>(null);
  const [logins, setLogins] = useState<Login[]>([]);
  const [typed, setTyped] = useState<string | null>(null);
  const [isHistoryOpen, setHistoryOpen] = useState(false);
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
    <Screen title="내 정보" onBack={() => router.dismissTo('/')} bar={<MainBar active="마이" />}>
      {loading.error ? (
        <>
          <Failure>{loading.error}</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={load} />
        </>
      ) : null}
      {me ? (
        <>
          <View style={styles.card}>
            <View style={styles.profile}>
              <View style={styles.face}><Icon name="user" size={26} /></View>
              <View style={styles.fill}>
                <Text style={styles.label}>이름</Text>
                <TextInput accessibilityLabel="이름" value={name} onChangeText={setTyped} maxLength={50} autoCorrect={false} style={styles.name} />
              </View>
              <Button small kind="outline" title="저장" busy={saving.busy} disabled={!name.trim() || name.trim() === me.name} onPress={rename} />
            </View>
            <Failure>{saving.error}</Failure>
            <View style={styles.facts}>
              {[
                ['아이디', me.login_id ?? '카카오로 가입'],
                ['휴대폰 번호', me.phone ?? '등록 안 됨'],
                ['생년월일', me.birth_date.replaceAll('-', '. ')],
                ['성별', me.gender === 'FEMALE' ? '여성' : '남성'],
                ['카카오 연결', me.is_kakao_linked ? '연결됨' : '연결 안 됨'],
              ].map(([label, value]) => (
                <View key={label} style={styles.fact}><Text style={styles.label}>{label}</Text><Text style={styles.value}>{value}</Text></View>
              ))}
              <View style={styles.fact}>
                <Text style={styles.label}>미결제 금액</Text>
                <Badge text={`${me.unpaid_amount_krw.toLocaleString('ko-KR')}원`} tone={me.unpaid_amount_krw > 0 ? 'bad' : 'primary'} />
              </View>
            </View>
          </View>
          <Links title="이용 및 결제" items={USING} />
          <Links title="설정 및 관리" items={settingsOf(!!me.phone)}>
            <LinkRow icon="clock" tint={color.ink} title="최근 로그인" right={isHistoryOpen ? '닫기' : `${logins.length}건`} onPress={() => setHistoryOpen(!isHistoryOpen)} />
          </Links>
          {isHistoryOpen ? (
            <>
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
          ) : null}
        </>
      ) : loading.busy ? (
        <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
      ) : null}
      <Failure>{leaving.error}</Failure>
      <View style={styles.leave}>
        <Leave title="로그아웃" isBusy={leaving.busy} onPress={logOut} />
        <View style={styles.bar} />
        <Leave title="회원 탈퇴" onPress={() => router.push('/me/withdraw')} />
      </View>
    </Screen>
  );
}

function Links({ title, items, children }: { title: string; items: Item[]; children?: ReactNode }) {
  const router = useRouter();
  return (
    <View style={styles.links}>
      <Heading title={title} />
      <View>
        {items.map(([icon, name, href]) => <LinkRow key={name} icon={icon} tint={color.ink} title={name} onPress={() => router.push(href)} />)}
        {children}
      </View>
    </View>
  );
}

function Leave({ title, isBusy, onPress }: { title: string; isBusy?: boolean; onPress: () => void }) {
  return (
    <Pressable onPress={onPress} disabled={isBusy} accessibilityRole="button" accessibilityLabel={title} accessibilityState={{ disabled: !!isBusy, busy: !!isBusy }} style={({ pressed }) => [styles.leaving, pressed || isBusy ? { opacity: 0.6 } : null]}>
      <Text style={styles.label}>{title}</Text>
    </Pressable>
  );
}

const styles = StyleSheet.create({
  card: { paddingHorizontal: 18, borderWidth: 1, borderColor: color.border, borderRadius: 16, backgroundColor: color.white },
  profile: { paddingVertical: 16, flexDirection: 'row', alignItems: 'center', gap: 14 },
  face: { width: 48, height: 48, borderRadius: 24, alignItems: 'center', justifyContent: 'center', backgroundColor: color.tint },
  fill: { flex: 1, minWidth: 0 },
  label: { fontSize: size.item, color: color.sub },
  name: { minHeight: 32, padding: 0, fontSize: size.heading, fontWeight: '700', color: color.ink },
  facts: { paddingVertical: 14, gap: 12, borderTopWidth: 1, borderTopColor: color.line },
  fact: { minHeight: 22, flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 12 },
  value: { flexShrink: 1, fontSize: size.item, fontWeight: '600', textAlign: 'right', color: color.ink },
  links: { gap: 6, paddingBottom: 12, borderBottomWidth: 1, borderBottomColor: color.line },
  leave: { flexDirection: 'row', alignItems: 'center' },
  leaving: { flex: 1, minHeight: 48, alignItems: 'center', justifyContent: 'center' },
  bar: { width: 1, height: 16, backgroundColor: color.border },
});
