import { Button, Failure, Screen, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useEffect, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { loadTrip } from '../../features/navigation/api';
import { Drive } from '../../features/navigation/drive';

export default function TripScreen() {
  const router = useRouter();
  const [loaded, setLoaded] = useState<Awaited<ReturnType<typeof loadTrip>>>();
  const { error, run } = useTask();
  const load = () => run(async () => setLoaded(await loadTrip()));
  useEffect(() => void load(), []);
  const leave = () => (router.canGoBack() ? router.back() : router.replace('/'));
  if (loaded) return <Drive {...loaded} onLeave={leave} />;
  return (
    <Screen label="배차" title="승차장으로 이동" onBack={leave}>
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="다시 시도" onPress={load} />
        </>
      ) : <ActivityIndicator accessibilityLabel="경로를 찾는 중" />}
    </Screen>
  );
}
