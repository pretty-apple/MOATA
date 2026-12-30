import { Button, color, Failure, Field, Theme } from '@moata/shared';
import { useContext, useEffect, useReducer, useState } from 'react';
import { Image, KeyboardAvoidingView, Modal, Platform, Pressable, StyleSheet, Text, View } from 'react-native';
import { SafeAreaProvider } from 'react-native-safe-area-context';

import { useGps } from '../navigation/gps';
import type { Position } from '../navigation/guide';
import { clock, Details, Heading } from '../navigation/parts';
import { MeterField, Option } from './inputs';
import { changeOf, interruptProblem, isFresh, latest, REASONS, type Reason } from './interrupt';
import { currentStop, headcount, isAlighted, isBoarded, names, people, type Trip } from './rules';
import { Page } from './screens';

export type Interruption = { reason: Reason; detail: string; meter: number; position: Position };
type Props = { trip: Trip; active: boolean; position: Position | null; busy: boolean; error: string; onClose: () => void; onSend: (what: Interruption) => void };

export function InterruptScreen({ trip, active, position, busy, error, onClose, onSend }: Props) {
  const theme = useContext(Theme);
  const [reason, setReason] = useState<Reason | null>(null);
  const [open, setOpen] = useState(false);
  const [detail, setDetail] = useState('');
  const [meter, setMeter] = useState('');
  const [seen, setSeen] = useState(trip);
  const [sent, setSent] = useState(false);
  const [found, setFound] = useState<Position | null>(null);
  const [, tick] = useReducer((count: number) => count + 1, 0);
  const gps = useGps(active, setFound, true);
  useEffect(() => {
    const timer = setInterval(tick, 1000);
    return () => clearInterval(timer);
  }, []);

  const here = latest(position, found);
  const last = trip.meter_total_krw;
  const check = () => interruptProblem({ reason, meter, last, position: here, now: Date.now(), gpsProblem: gps.problem });
  const problem = check();
  const change = changeOf(seen, trip);
  const chosen = REASONS.find(([value]) => value === reason)?.[1];
  const riding = people(trip).filter(isBoarded);
  const left = people(trip).filter(isAlighted);
  const close = () => {
    if (!busy) onClose();
  };
  const send = () => {
    if (check() || !reason || !here) return;
    setSent(true);
    onSend({ reason, detail: detail.trim(), meter: Number(meter), position: here });
  };

  return (
    <Modal visible animationType="slide" onRequestClose={close}>
      <SafeAreaProvider>
        <KeyboardAvoidingView behavior={Platform.OS === 'ios' ? 'padding' : 'height'} style={styles.fill}>
          <Page
            title="운행 중단" tool={require('../../../assets/navigation/headset.png')} toolLabel="고객센터" onLeave={close} error={sent && !change ? error : ''}
            footer={(
              <View style={styles.footer}>
                {!change && problem ? (
                  <View style={styles.problem}>
                    <Text accessibilityLiveRegion="polite" style={styles.hint}>{problem}</Text>
                    {gps.problem && !isFresh(here, Date.now()) ? <Button small kind="soft" title="다시 시도" onPress={gps.retry} /> : null}
                  </View>
                ) : null}
                <View style={styles.actions}>
                  <View style={styles.third}><Button kind="soft" title="돌아가기" disabled={busy} onPress={close} /></View>
                  <View style={styles.fill}>
                    <Theme.Provider value={{ ...theme, primary: color.bad }}>
                      {change
                        ? <Button title="바뀐 내용 확인" busy={busy} onPress={() => setSeen(trip)} />
                        : <Button title="중단 확인" busy={busy} disabled={!!problem} onPress={send} />}
                    </Theme.Provider>
                  </View>
                </View>
              </View>
            )}>
            <Heading title="어떤 문제가 생겼나요?" subtitle={`${currentStop(trip)?.name ?? ''} 방향 이동 중`} />
            {change ? <Failure>{`${change} 아래 내용을 다시 확인해 주세요.`}</Failure> : null}
            <Details
              items={[
                ...left.map((p, i): [string, string] => [i ? `하차 완료 ${i + 1}` : '하차 완료', `${p.display_name} · ${p.alighted_at ? clock(Date.parse(p.alighted_at)) : '-'}`]),
                ['탑승 중', names(riding)],
              ]}
            />
            <View style={styles.group}>
              <Text style={styles.label}>중단 사유</Text>
              <Pressable
                onPress={() => setOpen(!open)} disabled={busy} accessibilityRole="button" accessibilityLabel={`중단 사유 ${chosen ?? '고르기'}`}
                accessibilityState={{ expanded: open, disabled: busy }} style={styles.select}>
                <Text style={[styles.selected, chosen ? null : { color: '#526680' }]}>{chosen ?? '사유를 골라 주세요'}</Text>
                <Image source={require('../../../assets/navigation/back.png')} style={[styles.arrow, open ? { transform: [{ rotate: '90deg' }] } : null]} />
              </Pressable>
              {open ? (
                <View accessibilityRole="radiogroup" style={styles.group}>
                  {REASONS.map(([value, title]) => (
                    <Option
                      key={value} title={title} chosen={reason === value} disabled={busy}
                      onPress={() => {
                        setReason(value);
                        setOpen(false);
                      }}
                    />
                  ))}
                </View>
              ) : null}
            </View>
            <Field label="상세 내용 (선택)" value={detail} onChangeText={setDetail} maxLength={500} multiline editable={!busy} />
            <MeterField text={meter} onChange={setMeter} last={last} disabled={busy} />
            <View style={styles.warning}>
              <Text style={styles.warningTitle}>남은 {headcount(trip, riding)}명의 운행을 중단해요.</Text>
              {left.length ? <Text style={styles.warningText}>먼저 하차한 {names(left)} 님의 기록은 유지돼요.</Text> : null}
              <Text style={styles.warningText}>운행 준비로 바뀌어 새 배차가 오지 않아요.</Text>
            </View>
          </Page>
        </KeyboardAvoidingView>
      </SafeAreaProvider>
    </Modal>
  );
}

const styles = StyleSheet.create({
  fill: { flex: 1 },
  third: { flex: 0.48 },
  footer: { gap: 10 },
  problem: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  hint: { flex: 1, fontSize: 14, fontWeight: '600', color: '#526680' },
  actions: { flexDirection: 'row', gap: 12 },
  group: { gap: 8 },
  label: { fontSize: 14, fontWeight: '700', color: '#526680' },
  select: { minHeight: 50, flexDirection: 'row', alignItems: 'center', paddingHorizontal: 15, borderRadius: 12, backgroundColor: '#f3f6fa' },
  selected: { flex: 1, fontSize: 16, fontWeight: '700', color: color.ink },
  arrow: { width: 9, height: 15, transform: [{ rotate: '-90deg' }] },
  warning: { gap: 6, padding: 15, borderRadius: 12, backgroundColor: '#fdeef0' },
  warningTitle: { fontSize: 15, fontWeight: '700', color: color.bad },
  warningText: { fontSize: 14, fontWeight: '500', color: '#526680' },
});
