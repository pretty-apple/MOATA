import { Button, Check, Failure, Note, Screen, useTask, color } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useEffect, useState } from 'react';
import { ActivityIndicator, View } from 'react-native';

import { api } from '../../features/auth/api';

const PATH = '/customer/me/notification-preferences';
const LABELS = {
  is_dispatch_enabled: '배차·도착 알림',
  is_case_result_enabled: '문의 결과 알림',
  is_benefit_enabled: '혜택 알림 (마케팅 정보 수신 동의)',
  is_location_agreed: '위치 이용 동의',
};
type Name = keyof typeof LABELS;
type Settings = Record<Name, boolean>;

export default function NotificationSettings() {
  const router = useRouter();
  const [settings, setSettings] = useState<Settings | null>(null);
  const [result, setResult] = useState('');
  const loading = useTask();
  const saving = useTask();

  const load = () => loading.run(async () => setSettings(await api.request<Settings>('GET', PATH)));
  useEffect(() => void load(), []);

  const change = (name: Name, value: boolean) =>
    saving.run(async () => {
      setResult('');
      setSettings(await api.request<Settings>('PATCH', PATH, { body: { [name]: value } }));
      if (name === 'is_benefit_enabled') setResult(`${new Date().toLocaleDateString('ko-KR')} 모아타 혜택 알림 수신${value ? '에 동의했어요.' : ' 동의를 취소했어요.'}`);
    });

  return (
    <Screen title="알림 설정" onBack={() => (router.canGoBack() ? router.back() : router.replace('/me/notifications'))}>
      {loading.error ? (
        <>
          <Failure>{loading.error}</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={load} />
        </>
      ) : null}
      {settings ? (
        <>
          {(Object.keys(LABELS) as Name[]).map((name) => (
            <Check key={name} label={LABELS[name]} checked={settings[name]} disabled={saving.busy} onChange={(value) => change(name, value)} />
          ))}
          <View accessibilityLiveRegion="polite">{result ? <Note title={result} /> : null}</View>
          <Failure>{saving.error}</Failure>
          <Note title="알림을 꺼도 알림 목록에서는 볼 수 있어요.">위치 이용에 동의하지 않아도 출발지를 직접 골라 택시를 부를 수 있어요.</Note>
        </>
      ) : loading.busy ? (
        <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
      ) : null}
    </Screen>
  );
}
