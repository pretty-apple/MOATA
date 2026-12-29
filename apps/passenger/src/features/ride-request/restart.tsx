import { Button, Note, Screen } from '@moata/shared';
import { useRouter } from 'expo-router';

import { PATHS } from './handoff';

/** 앞 화면의 값을 받지 못했을 때. 주소를 직접 열었거나 값이 빠졌다. */
export function RestartRide() {
  const router = useRouter();
  return (
    <Screen title="처음부터 다시 골라 주세요" footer={<Button title="출발지와 목적지 고르기" onPress={() => router.replace(PATHS.route)} />}>
      <Note title="앞 화면에서 고른 내용을 받지 못했어요." />
    </Screen>
  );
}
