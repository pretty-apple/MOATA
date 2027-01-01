import { Button, color, Failure, Field, Note, Screen, useIdempotencyKey, useTask, size, Text } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useEffect, useState } from 'react';
import { ActivityIndicator, Pressable, StyleSheet, View } from 'react-native';

import { api } from '../../features/auth/api';
import { CATEGORIES, categoryName, STATUS, timeOf, type Case } from '../../features/support';

export default function Support() {
  const router = useRouter();
  const [cases, setCases] = useState<Case[] | null>(null);
  const [last, setLast] = useState({ page: 0, hasMore: false });
  const [category, setCategory] = useState<string>('');
  const [body, setBody] = useState('');
  const [sent, setSent] = useState(0);
  const loading = useTask();
  const sending = useTask();
  const keyFor = useIdempotencyKey();

  const load = (page: number) =>
    loading.run(async () => {
      const found = await api.request<{ items: Case[]; size: number; total_count: number }>('GET', `/driver/cases?page=${page}`);
      setCases((old) => [...(old ?? []), ...found.items.filter((item) => !old?.some((one) => one.case_id === item.case_id))]);
      setLast({ page, hasMore: page * found.size < found.total_count });
    });
  useEffect(() => void load(1), []);

  const send = () =>
    sending.run(async () => {
      const asked = { category, body: body.trim() };
      const made = await api.request<Case>('POST', '/driver/cases', { body: asked, idempotencyKey: keyFor({ ...asked, sent }) });
      setSent(sent + 1);
      setCases((old) => [made, ...(old ?? []).filter((one) => one.case_id !== made.case_id)]);
      setBody('');
      setCategory('');
    });

  return (
    <Screen
      title="고객센터" onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))}
      footer={<Button title="문의 보내기" busy={sending.busy} disabled={!category || !body.trim()} onPress={send} />}>
      <View style={styles.choices}>
        {CATEGORIES.map(([code, name]) => (
          <Button key={code} small kind={category === code ? 'primary' : 'soft'} title={name} disabled={sending.busy} onPress={() => setCategory(code)} />
        ))}
      </View>
      <Field label="문의 내용" value={body} onChangeText={setBody} maxLength={2000} multiline editable={!sending.busy} />
      <Failure>{sending.error}</Failure>
      <Text accessibilityRole="header" style={styles.header}>내 문의</Text>
      {cases?.length === 0 ? <Note title="아직 보낸 문의가 없어요." /> : null}
      {cases?.map((one) => (
        <Pressable
          key={one.case_id} accessibilityRole="button" accessibilityHint="누르면 답변을 볼 수 있어요" style={styles.case}
          onPress={() => router.push({ pathname: '/support/[caseId]', params: { caseId: one.case_id } })}>
          <Text style={styles.name}>{categoryName(one.category)} · {STATUS[one.status]}</Text>
          <Text style={styles.sub}>{one.case_no} · {timeOf(one.created_at)}</Text>
        </Pressable>
      ))}
      {loading.error ? (
        <>
          <Failure>{loading.error}</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={() => load(last.page + 1)} />
        </>
      ) : loading.busy ? (
        <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
      ) : last.hasMore ? (
        <Button kind="soft" title="더 보기" onPress={() => load(last.page + 1)} />
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  choices: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  header: { fontSize: size.body, fontWeight: '700', color: color.ink },
  case: { padding: 16, gap: 6, borderWidth: 1, borderColor: color.line, borderRadius: 12 },
  name: { fontSize: size.body, fontWeight: '600', color: color.ink },
  sub: { fontSize: size.note, color: color.sub },
});
