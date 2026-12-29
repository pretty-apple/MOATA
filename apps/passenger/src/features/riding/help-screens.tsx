import { Button, Failure, Field, Note, Theme, color, useTask } from '@moata/shared';
import * as Location from 'expo-location';
import { useContext, useEffect, useState } from 'react';
import { Linking, StyleSheet, Text } from 'react-native';

import { api } from '../auth/api';
import { recordOpening, type Here, type Report } from './help';
import { Page } from './parts';

async function locate(): Promise<Here | null> {
  if (!(await Location.getForegroundPermissionsAsync()).granted) return null;
  const recent = await Location.getLastKnownPositionAsync({ maxAge: 60_000 });
  const { coords } = recent ?? (await Location.getCurrentPositionAsync({ accuracy: Location.Accuracy.High }));
  return { lat: coords.latitude, lng: coords.longitude };
}

export function EmergencyScreen({ callId, session, plate, onBack }: { callId: string; session: number; plate: string | null; onBack: () => void }) {
  const theme = useContext(Theme);
  const [isFailed, setFailed] = useState(false);
  const [isCallFailed, setCallFailed] = useState(false);
  useEffect(() => void recordOpening({ request: api.inSession(session), callId, locate }).catch(() => setFailed(true)), []);

  return (
    <Page title="긴급 도움" subtitle="위험하면 바로 112에 전화하세요." onBack={onBack}>
      <Theme.Provider value={{ ...theme, primary: color.bad }}>
        <Button title="112에 전화하기" onPress={() => void Linking.openURL('tel:112').catch(() => setCallFailed(true))} />
      </Theme.Provider>
      <Failure>{isCallFailed ? '전화 앱을 열지 못했어요. 전화 앱에서 112를 직접 눌러 주세요.' : ''}</Failure>
      <Text style={styles.label}>경찰에 알려 줄 차량 번호</Text>
      <Text accessibilityLabel={`차량 번호 ${plate ?? '확인 중'}`} style={styles.plate}>{plate ?? '확인 중'}</Text>
      <Note title="앱이 대신 신고하지 않아요">112에 직접 전화해야 신고돼요.</Note>
      {isFailed ? <Note title="이 화면을 연 기록은 남기지 못했어요">전화는 그대로 할 수 있어요.</Note> : null}
    </Page>
  );
}

type ReportProps = { text: string; onText: (text: string) => void; onSend: () => Promise<Report>; onBack: () => void };

export function ReportScreen({ text, onText, onSend, onBack }: ReportProps) {
  const { busy, error, run } = useTask();
  return (
    <Page
      title="타지 않았나요?" subtitle="택시에 타지 않았는데 운행이 시작됐다면 신고해 주세요." onBack={onBack}
      footer={
        <>
          <Button title="타지 않았다고 신고" busy={busy} onPress={() => run(async () => { await onSend(); onBack(); })} />
          <Button kind="soft" title="돌아가기" disabled={busy} onPress={onBack} />
        </>
      }>
      <Failure>{error}</Failure>
      <Field label="상황 설명 (선택)" value={text} onChangeText={onText} maxLength={2000} multiline editable={!busy} placeholder="예: 차량을 만나지 못했어요" />
    </Page>
  );
}

const styles = StyleSheet.create({
  label: { fontSize: 14, color: color.sub },
  plate: { fontSize: 34, fontWeight: '800', color: color.ink },
});
