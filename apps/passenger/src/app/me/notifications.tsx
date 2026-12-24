import { ApiError, Button, color, Failure, Note, Screen, Theme, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useContext, useEffect, useState } from 'react';
import { ActivityIndicator, Pressable, StyleSheet, Text, View } from 'react-native';

import { api } from '../../features/auth/api';

const PATH = '/customer/me/notifications';
const CATEGORY = { INVITATION: '초대', DISPATCH: '배차', TRIP: '운행', PAYMENT: '결제', CASE: '문의', BENEFIT: '혜택' };
type Notice = { notification_id: string; category: keyof typeof CATEGORY; title: string; target: { type: string; id: string } | null; occurred_at: string; read_at: string | null };
type Page = { items: Notice[]; page: number; size: number; total_count: number };

export default function Notifications() {
  const router = useRouter();
  const theme = useContext(Theme);
  const [notices, setNotices] = useState<Notice[] | null>(null);
  const [last, setLast] = useState({ page: 0, hasMore: false });
  const loading = useTask();
  const [failure, setFailure] = useState('');

  const load = (page: number) =>
    loading.run(async () => {
      const found = await api.request<Page>('GET', `${PATH}?page=${page}`);
      setNotices((old) => {
        const kept = page === 1 ? [] : (old ?? []);
        return [...kept, ...found.items.filter((item) => !kept.some((one) => one.notification_id === item.notification_id))];
      });
      setLast({ page, hasMore: page * found.size < found.total_count });
    });
  useEffect(() => void load(1), []);

  const pickupOf = ({ category, target }: Notice) => (category === 'DISPATCH' && target?.type === 'CALL' ? target.id : null);

  const open = (notice: Notice) => {
    if (!notice.read_at) void read(notice);
    const callId = pickupOf(notice);
    if (callId) router.push({ pathname: '/calls/[callId]/pickup', params: { callId } });
  };

  const read = async (notice: Notice) => {
    setFailure('');
    try {
      const changed = await api.request<Notice>('PATCH', `${PATH}/${notice.notification_id}`, { body: { is_read: true } });
      setNotices((old) => old?.map((one) => (one.notification_id === changed.notification_id ? changed : one)) ?? null);
    } catch (e) {
      setFailure(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.');
    }
  };

  return (
    <Screen
      title="알림" onBack={() => router.dismissTo('/me')}
      footer={<Button kind="soft" title="알림 설정" onPress={() => router.push('/me/notification-settings')} />}>
      <Failure>{failure}</Failure>
      {notices?.length === 0 ? <Note title="아직 받은 알림이 없어요." /> : null}
      {notices?.map((notice) => (
        <Pressable
          key={notice.notification_id} onPress={() => open(notice)} disabled={!!notice.read_at && !pickupOf(notice)} accessibilityRole="button"
          accessibilityHint={pickupOf(notice) ? '누르면 승차 안내가 열려요' : notice.read_at ? undefined : '누르면 읽음으로 바뀌어요'}
          style={[styles.notice, notice.read_at ? null : { backgroundColor: theme.tint }]}>
          <View style={styles.top}>
            <Text style={[styles.category, { color: theme.primary }]}>{CATEGORY[notice.category]}{notice.read_at ? '' : ' · 안 읽음'}</Text>
            <Text style={styles.time}>{new Date(notice.occurred_at).toLocaleString('ko-KR', { dateStyle: 'short', timeStyle: 'short' })}</Text>
          </View>
          <Text style={styles.title}>{notice.title}</Text>
        </Pressable>
      ))}
      {loading.error ? (
        <>
          <Failure>{loading.error}</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={() => load(last.page + 1)} />
        </>
      ) : loading.busy ? (
        <ActivityIndicator accessibilityLabel="불러오는 중" />
      ) : last.hasMore ? (
        <Button kind="soft" title="더 보기" onPress={() => load(last.page + 1)} />
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  notice: { padding: 16, gap: 8, borderWidth: 1, borderColor: color.line, borderRadius: 12 },
  top: { flexDirection: 'row', justifyContent: 'space-between', gap: 12 },
  category: { fontSize: 13, fontWeight: '700' },
  time: { fontSize: 13, color: color.sub },
  title: { fontSize: 15, lineHeight: 21, fontWeight: '600', color: color.ink },
});
