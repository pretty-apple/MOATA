import { ApiError, Button, Failure, Note, Rows, Screen, color, fileUrl, useTask } from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, Image, StyleSheet, Text, View } from 'react-native';

import { api, useSession } from '../../../features/auth/api';
import { BenefitsLink } from '../../../features/benefits/BenefitsLink';
import { AiCall } from '../../../features/pickup/ai-call';
import { DriverMessages } from '../../../features/pickup/driver-messages';
import { ShareLocation } from '../../../features/pickup/share-location';

type Guide = {
  pickup: { name: string; bay_name: string };
  sign_text: string | null;
  walk_seconds: number | null;
  vehicle: { plate_number: string; model: string | null; taxi_type: 'MEDIUM' | 'LARGE' | 'DELUXE'; color: string | null };
  driver: { name: string; photo_url: string | null };
  vehicle_location: { is_delayed: boolean } | null;
  is_path_blocked: boolean;
};
const REFRESH_MS = 30_000;
const TAXI = { MEDIUM: '중형', LARGE: '대형', DELUXE: '모범' };

export default function Pickup() {
  const { callId } = useLocalSearchParams<{ callId: string }>();
  const { session } = useSession();
  return <PickupGuide key={`${session}/${callId}`} callId={encodeURIComponent(callId)} />;
}

function PickupGuide({ callId }: { callId: string }) {
  const router = useRouter();
  const [guide, setGuide] = useState<Guide | null>(null);
  const { busy, error, run } = useTask();
  const load = () =>
    run(async () => {
      try {
        const next = await api.request<Guide>('GET', `/customer/calls/${callId}/pickup-guide`);
        setGuide((old) => (old?.driver.photo_url && next.driver.photo_url && old.driver.name === next.driver.name && old.vehicle.plate_number === next.vehicle.plate_number ? { ...next, driver: old.driver } : next));
      } catch (e) {
        if (e instanceof ApiError && [403, 404, 409].includes(e.status)) setGuide(null);
        if (e instanceof ApiError && e.status === 409) throw new ApiError(e.status, e.code, '지금은 승차 안내를 볼 수 없어요. 배차가 아직 확정되지 않았거나, 취소됐거나, 운행이 끝났을 수 있어요.');
        throw e;
      }
    });
  useFocusEffect(
    useCallback(() => {
      void load();
      const timer = setInterval(load, REFRESH_MS);
      return () => clearInterval(timer);
    }, [callId]),
  );
  const ride = `${callId} ${guide?.vehicle.plate_number}`;

  return (
    <Screen title="승차 안내" subtitle="차량 번호를 확인하고 타세요." onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))}>
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="다시 불러오기" busy={busy} onPress={load} />
        </>
      ) : null}
      {guide ? (
        <>
          <DriverMessages key={ride} callId={callId} ride={ride} />
          <Rows
            items={[
              ['승차 지점', `${guide.pickup.name} ${guide.pickup.bay_name}`],
              ...(guide.sign_text ? [['표지판', guide.sign_text] as [string, string]] : []),
              ...(guide.walk_seconds === null ? [] : [['걷는 시간', `약 ${Math.ceil(guide.walk_seconds / 60)}분`] as [string, string]]),
            ]}
          />
          <View style={styles.driver}>
            {guide.driver.photo_url ? <Image source={{ uri: fileUrl(guide.driver.photo_url) }} accessibilityLabel={`${guide.driver.name} 기사님 사진`} style={styles.photo} /> : null}
            <View style={styles.driverText}>
              <Text style={styles.name}>{guide.driver.name} 기사님</Text>
              <Text style={styles.sub}>{guide.driver.photo_url ? '타기 전에 얼굴을 확인해 주세요.' : '등록된 사진이 없어요.'}</Text>
            </View>
          </View>
          <Rows
            items={[
              ['차량 번호', guide.vehicle.plate_number],
              ['차량', [guide.vehicle.color, guide.vehicle.model, TAXI[guide.vehicle.taxi_type]].filter(Boolean).join(' · ')],
            ]}
          />
          {guide.is_path_blocked ? <Note title="걷는 길이 막혀 있어요">현장 안내를 따라 주세요.</Note> : null}
          {guide.vehicle_location ? null : <Note title="차량 위치는 아직 볼 수 없어요">승차 지점에서 차량 번호를 확인해 주세요.</Note>}
          <AiCall key={ride} callId={callId} ride={ride} />
          <ShareLocation callId={callId} />
          <BenefitsLink callId={decodeURIComponent(callId)} />
        </>
      ) : busy ? (
        <ActivityIndicator accessibilityLabel="불러오는 중" />
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  driver: { flexDirection: 'row', alignItems: 'center', gap: 14 },
  photo: { width: 72, height: 72, borderRadius: 36, backgroundColor: color.line },
  driverText: { flex: 1, minWidth: 0 },
  name: { fontSize: 17, fontWeight: '700', color: color.ink },
  sub: { marginTop: 4, fontSize: 13, color: color.sub },
});
