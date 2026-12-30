import { Button, color, Failure, Screen, useTask } from '@moata/shared';
import { useEffect, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { loadTrip } from './api';
import { Drive } from './drive';

export function DemoTrip({ onLeave }: { onLeave: () => void }) {
  const [loaded, setLoaded] = useState<Awaited<ReturnType<typeof loadTrip>>>();
  const { error, run } = useTask();
  const load = () => run(async () => setLoaded(await loadTrip()));
  useEffect(() => void load(), []);
  if (loaded) return <Drive {...loaded} onLeave={onLeave} />;
  return (
    <Screen label="배차" title="승차장으로 이동" onBack={onLeave}>
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="다시 시도" onPress={load} />
        </>
      ) : <ActivityIndicator color={color.primary} accessibilityLabel="경로를 찾는 중" />}
    </Screen>
  );
}
