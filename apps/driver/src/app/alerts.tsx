import { Button, color, LinkRow, Note, Screen } from '@moata/shared';
import { useRouter } from 'expo-router';
import { View } from 'react-native';

import { useAlerts } from '../features/alerts/use-alerts';
import { MainBar } from '../features/entry/main-bar';
import { useDuty } from '../features/shift/provider';

export default function Alerts() {
  const router = useRouter();
  const { duty, state: { error } } = useDuty();
  const alerts = useAlerts();
  return (
    <Screen title="알림" subtitle="지금 확인할 일을 모아 보여 드려요." onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))} bar={<MainBar active="알림" />}>
      {alerts.length ? (
        <View>
          {alerts.map(({ key, icon, isBad, title, sub, to }) => (
            <LinkRow key={key} icon={icon} tint={isBad ? color.bad : undefined} title={title} sub={sub} onPress={to ? () => router.navigate(to) : undefined} />
          ))}
        </View>
      ) : <Note title="지금 확인할 알림이 없어요.">배차 요청이나 승차장 변경 제안이 오면 여기에 보여요.</Note>}
      {error ? <Button kind="outline" title="영업 상태 다시 확인" onPress={() => void duty.load()} /> : null}
    </Screen>
  );
}
