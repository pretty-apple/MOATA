import { Button, Check, color, Failure, Text } from '@moata/shared';
import { useEffect, useState } from 'react';
import { KeyboardAvoidingView, Modal, ScrollView, StyleSheet, View } from 'react-native';

import { Details, Heading } from '../navigation/parts';
import { choose, exitsOf, keep, pickedOf, signOf, toggle, type Choice } from './early';
import { MeterField, Option } from './inputs';
import { isDone, meterProblem, names, type Party, type Stop, type Trip } from './rules';

type Props = { trip: Trip; busy: boolean; error: string; onClose: () => void; onSend: (stop: Stop, party: Party, meter: number) => void };

export function EarlyForm({ trip, busy, error, onClose, onSend }: Props) {
  const [picking, setPicking] = useState<Choice>({ sequence: null, ids: [] });
  const [seen, setSeen] = useState(() => signOf(trip, keep(trip, picking)));
  const [checking, setChecking] = useState(false);
  const [meter, setMeter] = useState('');
  const [sent, setSent] = useState<string[]>([]);
  const exits = exitsOf(trip);
  const choice = keep(trip, picking);
  const picked = pickedOf(trip, choice);
  const changed = signOf(trip, choice) !== seen;
  const over = !exits.length || (sent.length > 0 && isDone({ type: 'alight', ids: sent }, trip));

  useEffect(() => {
    if (over) onClose();
  }, [over]);
  if (over) return null;

  const pick = (next: Choice, check = false) => {
    setPicking(next);
    setSeen(signOf(trip, next));
    setChecking(check);
    setSent([]);
  };
  const close = () => {
    if (!busy) onClose();
  };
  const confirming = checking && !changed && picked;
  const problem = picked && picked.exit.meter === null ? meterProblem(meter, trip.meter_total_krw) : '';
  const send = () => {
    if (!picked || problem) return;
    setSent(choice.ids);
    onSend(picked.exit.stop, picked.party, picked.exit.meter ?? Number(meter));
  };

  return (
    <Modal visible transparent animationType="fade" onRequestClose={close}>
      <KeyboardAvoidingView behavior="padding" style={styles.dim}>
        <View accessibilityViewIsModal style={styles.form}>
          {confirming ? (
            <ScrollView style={styles.scroll} contentContainerStyle={styles.body} keyboardShouldPersistTaps="handled">
              <Heading title="하차를 확인해 주세요" subtitle="요금은 운행이 끝난 뒤 정산해요" />
              <Details items={[['승객', `일행 ${picked.party.order} · ${names(picked.party.members)}`], ['내리는 곳', picked.exit.stop.name]]} />
              {picked.exit.meter === null ? <MeterField text={meter} onChange={setMeter} last={trip.meter_total_krw} disabled={busy} /> : null}
            </ScrollView>
          ) : (
            <ScrollView style={styles.scroll} contentContainerStyle={styles.body}>
              <Heading title="다른 승객이 먼저 내려요" subtitle="한 번에 한 일행씩 처리해 주세요." />
              {changed ? <Failure>운행 상태가 바뀌었어요. 다시 확인해 주세요.</Failure> : null}
              {exits.length > 1 ? (
                <View accessibilityRole="radiogroup" style={styles.group}>
                  <Text accessibilityRole="header" style={styles.section}>어디에서 내리나요?</Text>
                  {exits.map(({ stop, isPast }) => (
                    <Option
                      key={stop.stop_id} title={`${isPast ? '방금 정차한' : '지금 가는'} ${stop.name}`} chosen={choice.sequence === stop.sequence} disabled={busy}
                      onPress={() => pick(choose(choice, stop.sequence))}
                    />
                  ))}
                </View>
              ) : <Details items={[['내리는 곳', exits[0].stop.name]]} />}
              {exits.find(({ stop }) => stop.sequence === choice.sequence)?.parties.map(({ callId, order, members }) => (
                <View key={callId} style={styles.group}>
                  <Text accessibilityRole="header" style={styles.section}>일행 {order}</Text>
                  {members.map((p) => (
                    <Check
                      key={p.participant_id} label={p.display_name} checked={choice.ids.includes(p.participant_id)} disabled={busy}
                      onChange={() => pick(toggle(trip, choice, p.participant_id))}
                    />
                  ))}
                </View>
              ))}
            </ScrollView>
          )}
          {error && sent.length ? <Failure>{error}</Failure> : null}
          <View style={styles.actions}>
            <View style={styles.third}>
              <Button kind="soft" title={confirming ? '이전' : '닫기'} disabled={busy} onPress={() => (confirming ? pick(choice) : close())} />
            </View>
            <View style={styles.fill}>
              {confirming
                ? <Button title="하차 확인" busy={busy} disabled={!!problem} onPress={send} />
                : <Button title="다음" busy={busy} disabled={!picked} onPress={() => pick(choice, true)} />}
            </View>
          </View>
        </View>
      </KeyboardAvoidingView>
    </Modal>
  );
}

const styles = StyleSheet.create({
  dim: { flex: 1, justifyContent: 'center', padding: 21, backgroundColor: '#12244099' },
  form: { maxHeight: '100%', padding: 21, gap: 18, borderRadius: 20, backgroundColor: '#ffffff' },
  scroll: { flexGrow: 0, flexShrink: 1 },
  body: { gap: 18 },
  group: { gap: 10 },
  section: { fontSize: 16, fontWeight: '800', color: color.ink },
  actions: { flexDirection: 'row', gap: 12 },
  third: { flex: 0.48 },
  fill: { flex: 1 },
});
