import { Button, Failure, Note, Rows, useTask } from '@moata/shared';

import { View } from 'react-native';
import { useEffect, useState } from 'react';
import { NavigationMap } from '../navigation/map';
import type { LatLng } from '../navigation/guide';
import { api } from '../auth/api';
import { useTaxi } from '../location/sumo';

export function SumoGuide() {
  const taxi = useTaxi();
  const [line, setLine] = useState<LatLng[]>([]);
  const navigating = taxi?.leg === 0;
  useEffect(() => {
    if (!navigating) return;
    let active = true;
    api.request<LatLng[]>('GET', '/driver/sumo/route').then(points => {
      if (active) setLine(points);
    }).catch(() => {});
    return () => { active = false; };
  }, [navigating]);
  const end = line.at(-1);
  const { run, error, busy } = useTask();
  if (!taxi || taxi.error) return <Note title="잠실 SUMO 연결 확인 중" />;
  if (taxi.leg > 0) return null;
  const { ready, guided, meters, eta } = taxi;
  const km = (meters / 1000).toFixed(1);
  return (
    <>
      <Note title={ready ? '동문 앞에서 배차를 기다려요' : guided ? '동문 승차장으로 이동 중' : '잠실 동문 승차장을 추천해요'}>
        {taxi.time >= 300 ? '팬미팅이 끝났어요. 동문으로 승객이 몰리고 있어요.' : '실내체육관 팬미팅이 곧 끝나요. 세 행사장 관객의 동선을 나눠 배차해요.'}
      </Note>
      {guided && end && <View style={{ height: 210 }}><NavigationMap line={line} car={taxi} follow={!ready} moveMs={600} height={210}
        stops={[{ ...end, name: '동문 2번 칸', active: true }]} /></View>}
      <Rows items={[
        ['남은 거리', meters >= 1000 ? km + ' km' : meters + ' m', 'pin'],
        ['예상 시간', '약 ' + Math.max(1, Math.round(eta / 60)) + '분'],
        ['동문 2번 칸', '승객 3자리'],
        ['SUMO', taxi.traffic ? '도로 정보 ' + taxi.traffic : '기본 도로 속도'],
      ]} />
      <Failure>{error}</Failure>
      {!guided && <Button title="동문으로 안내" busy={busy} onPress={() => run(async () => { await api.request('POST', '/driver/sumo/guide', { body: {} }); })} />}
    </>
  );
}
