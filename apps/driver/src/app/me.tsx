import { Button, Failure, LinkRow, Screen } from '@moata/shared';
import { useRouter } from 'expo-router';
import { View } from 'react-native';

import { TAXI_TYPES } from '../features/application/labels';
import { useLogOut } from '../features/auth/log-out';
import { HandsFree } from '../features/boarding/hands-free';
import { VoiceChoice } from '../features/boarding/voice-choice';
import { MainBar } from '../features/entry/main-bar';
import { useDuty } from '../features/shift/provider';
import { DispatchSettings, EndShift } from '../features/shift/settings';

export default function MyInfo() {
  const router = useRouter();
  const { duty, state: { me, error } } = useDuty();
  const leaving = useLogOut();
  const vehicle = me?.vehicle;
  return (
    <Screen
      label="기사 정보" title={me ? `${me.name} 기사` : '기사 정보'} badge={me?.approval_status === 'APPROVED' ? '승인 완료' : undefined} subtitle={vehicle?.plate_number}
      onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))} bar={<MainBar active="정보" />} footer={me ? <EndShift key={me.shift?.shift_id ?? me.driver_id} /> : null}>
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="outline" title="영업 상태 다시 확인" onPress={() => void duty.load()} />
        </>
      ) : null}
      <View>
        {vehicle ? <LinkRow icon="car" title="내 차량 바꾸기" sub={`최대 ${vehicle.capacity}명`} right={TAXI_TYPES[vehicle.taxi_type]} onPress={() => router.push('/application')} /> : null}
        <LinkRow icon="receipt" title="운행 및 수익 내역" onPress={() => router.push('/history')} />
        {me ? <DispatchSettings key={me.driver_id} /> : null}
        <LinkRow icon="headset" title="고객센터" onPress={() => router.push('/support')} />
        <LinkRow icon="logout" title="로그아웃" disabled={leaving.busy} onPress={leaving.logOut} />
        <Failure>{leaving.error}</Failure>
        {__DEV__ ? <LinkRow icon="taxi" title="길 안내 시연 (개발용)" onPress={() => router.push('/trip/demo')} /> : null}
      </View>
      {vehicle ? <><HandsFree /><VoiceChoice /></> : null}
      <Button kind="plain" title="회원 탈퇴" onPress={() => router.push('/withdraw')} />
    </Screen>
  );
}
