import { Badge, Button, Note } from '@moata/shared';
import { useIsFocused, useRouter } from 'expo-router';
import { useCallback, useEffect, useMemo, useState } from 'react';

import type { Position } from '../navigation/guide';
import { Heading, Stats } from '../navigation/parts';
import { useForeground } from '../navigation/voice';
import { useDuty } from '../shift/provider';
import type { Trip } from '../trip/rules';
import { etaOf, isAtStop, leftOf, MapPage } from '../trip/screens';
import { useGuidance } from '../trip/use-guidance';
import { readZoneRoute } from './api';
import type { Zone } from './rules';
import { useRecommendation } from './watch';

const tripTo = ({ pickup_zone_id, name, lat, lng }: Zone): Trip => ({
  trip_id: pickup_zone_id, status: 'ASSIGNED', state_version: 0, pickup: null, entrance_name: name, pickup_at: null, boarding_deadline_at: null,
  started_at: null, meter_total_krw: null, passenger_count: 0,
  stops: [{ stop_id: pickup_zone_id, sequence: 1, kind: 'PICKUP', name, lat, lng, arrive_at: null, passengers: [] }],
});

export function ZoneGuideScreen() {
  const router = useRouter();
  const focused = useIsFocused();
  const { current } = useRecommendation();
  const { pending_request, trip } = useDuty().state.current ?? {};
  const zone = current?.status === 'ACCEPTED' ? current.pickup_zone : null;
  const isBusy = !!pending_request || !!trip;
  useEffect(() => {
    if (focused && !zone) router.dismissTo('/');
  }, [focused, !zone]);
  return zone ? <Guide key={zone.pickup_zone_id} zone={zone} active={focused && !isBusy} onLeave={() => router.dismissTo('/')} /> : null;
}

function Guide({ zone, active, onLeave }: { zone: Zone; active: boolean; onLeave: () => void }) {
  const foreground = useForeground();
  const { pickup_zone_id: id, name, lat, lng } = zone;
  const trip = useMemo(() => tripTo({ pickup_zone_id: id, name, lat, lng }), [id, name, lat, lng]);
  const read = useCallback((position: Position) => readZoneRoute(id, position), [id]);
  const guidance = useGuidance(trip, active && foreground, read);
  const [wide, setWide] = useState(true);
  const isReady = guidance.state !== null;
  const arrived = isAtStop(guidance);
  useEffect(() => {
    if (isReady) guidance.begin();
  }, [isReady]);
  useEffect(() => {
    if (arrived) setWide(false);
  }, [arrived]);
  const pins = useMemo(() => [{ lat, lng, name, active: true }], [lat, lng, name]);
  return (
    <MapPage
      guidance={guidance} onLeave={onLeave} pins={pins} place={name} onlyThisLeg wide={wide} onWide={setWide}
      notice={guidance.position ? undefined : 'GPS 신호를 찾는 중'} error=""
      footer={<Button kind={arrived ? 'primary' : 'outline'} title={arrived ? '홈에서 배차 기다리기' : '홈으로'} onPress={onLeave} />}>
      {wide ? null : (
        <>
          <Heading label="추천 승차장" title={arrived ? `${name}에 도착했어요` : name} subtitle="배차 요청이 오면 바로 알려 드려요." />
          <Badge text="배차 대기 중" />
          {arrived ? <Note title="안전한 곳에 세우고 배차를 기다려 주세요." /> : null}
        </>
      )}
      <Stats items={[['목적지', name], ['도착 예정', etaOf(guidance, id)], ['남은 거리', leftOf(guidance)]]} />
    </MapPage>
  );
}
