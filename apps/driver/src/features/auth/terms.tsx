import { Button, Check, color, size, Text } from '@moata/shared';
import { useState } from 'react';
import { StyleSheet, View } from 'react-native';

// 시험 서비스용 초안이다. 정식 약관과 보관 기간이 정해지면 바꾸고 terms_version도 올린다
const TEXT = {
  SERVICE: [
    '모아타는 승객의 호출을 기사님께 전달하고 승차와 하차를 돕는 서비스예요.',
    '택시운전자격이 있고 심사를 통과한 기사님만 배차를 받을 수 있어요.',
    '등록한 자격과 차량이 바뀌면 앱에서 다시 신청해 주세요.',
  ],
  PRIVACY: [
    '수집 항목: 이름, 휴대폰 번호, 얼굴 사진, 운전면허증, 택시운전자격증과 번호, 차량등록증, 차량 정보, 소속 회사(법인택시)',
    '이용 목적: 본인과 자격 확인, 배차, 승객 안내, 문의 처리',
    '배차된 승객에게 이름, 얼굴 사진, 차량 정보를 보여 줘요.',
    '보관 기간은 정식 약관에서 정해요.',
  ],
  LOCATION: [
    '영업 중일 때 휴대폰의 위치를 서버로 보내요. 앱이 화면에 없어도 보내요.',
    '이용 목적: 가까운 호출 배차, 길 안내, 승객에게 차량 위치와 도착 시간 안내',
    '영업을 마치면 보내지 않아요.',
  ],
} as const;

export function TermRow({ code, label, checked, onChange }: { code: keyof typeof TEXT; label: string; checked: boolean; onChange: (on: boolean) => void }) {
  const [isOpen, setOpen] = useState(false);
  return (
    <View>
      <View style={styles.row}>
        <View style={styles.check}><Check label={label} checked={checked} onChange={onChange} /></View>
        <Button small kind="plain" title={isOpen ? '접기' : '보기'} label={`${label} 내용 ${isOpen ? '접기' : '보기'}`} onPress={() => setOpen(!isOpen)} />
      </View>
      {isOpen ? (
        <View style={styles.box}>
          <Text style={styles.draft}>시험 서비스용 초안</Text>
          {TEXT[code].map((line) => <Text key={line} style={styles.line}>{line}</Text>)}
        </View>
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  row: { flexDirection: 'row', alignItems: 'center' },
  check: { flex: 1, minWidth: 0 },
  box: { marginTop: 4, padding: 14, gap: 6, borderRadius: 12, backgroundColor: color.canvas },
  draft: { fontSize: size.note, fontWeight: '700', color: color.sub },
  line: { fontSize: size.note, lineHeight: 20, color: color.ink },
});
