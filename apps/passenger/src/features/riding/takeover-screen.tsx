import { Button, Failure, Note, color, Text } from '@moata/shared';
import { StyleSheet, View } from 'react-native';

import { Page, VehicleCard } from './parts';
import { capText, noticeText, type Confirm, type TakeoverState } from './takeover';

type NoticeProps = { state: TakeoverState; onOpen: () => void; onRetry: () => void; onReload: () => void };

export function TakeoverNotice({ state: { notice, message, isBusy, isFailed }, onOpen, onRetry, onReload }: NoticeProps) {
  const text = noticeText(notice);
  return (
    <>
      <Failure>{message}</Failure>
      {text ? <Note title={text.title}>{text.note}</Note> : null}
      {text?.button ? <Button title={text.button} busy={isBusy} onPress={notice === 'OFFER' ? onOpen : onRetry} /> : null}
      {isFailed ? (
        <>
          <Failure>일행의 대표 정보를 불러오지 못했어요.</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={onReload} />
        </>
      ) : null}
    </>
  );
}

function Fact({ name, value }: { name: string; value: string }) {
  return (
    <View style={styles.fact}>
      <Text style={styles.name}>{name}</Text>
      <Text style={styles.value}>{value}</Text>
    </View>
  );
}

type ScreenProps = { confirm: Confirm; isChanged: boolean; isBusy: boolean; onSend: () => void; onBack: () => void };

export function TakeoverScreen({ confirm: { headcount, cap, vehicle }, isChanged, isBusy, onSend, onBack }: ScreenProps) {
  return (
    <Page
      title="대표를 이어받을까요?" onBack={onBack}
      footer={
        <>
          <Button title="대표 이어받기 확정" busy={isBusy} onPress={onSend} />
          <Button kind="soft" title="돌아가기" disabled={isBusy} onPress={onBack} />
        </>
      }>
      <Failure>{isChanged ? '내용이 바뀌었어요. 다시 확인해 주세요' : ''}</Failure>
      <View style={styles.facts}>
        <Fact name="함께 탈 인원" value={`${headcount}명`} />
        <Fact name="우리 일행 요금 상한" value={capText(cap)} />
      </View>
      <VehicleCard vehicle={vehicle} />
    </Page>
  );
}

const styles = StyleSheet.create({
  facts: { padding: 16, borderRadius: 12, backgroundColor: '#f6f8fc', gap: 16 },
  fact: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'space-between', columnGap: 16 },
  name: { fontSize: 14, color: color.sub },
  value: { flexGrow: 1, fontSize: 14, fontWeight: '700', color: color.ink, textAlign: 'right' },
});
