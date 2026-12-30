import { Button, Failure, Note, Rows, Screen, useTask, color } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { type HistoryEntry, listHistory } from '../../../features/benefits/api';
import { describeEntry } from '../../../features/benefits/benefits';

export default function BenefitHistory() {
    const router = useRouter();
    const [entries, setEntries] = useState<HistoryEntry[] | null>(null);
    const [last, setLast] = useState({ page: 0, hasMore: false });
    const { busy, error, run } = useTask();
    const load = (page: number) =>
        run(async () => {
            const found = await listHistory(page);
            setEntries((old) =>
                page === 1
                    ? found.items
                    : [
                          ...(old ?? []),
                          // 그사이 새 줄이 생기면 앞 쪽의 줄이 다시 온다
                          ...found.items.filter(
                              (item) =>
                                  !old?.some(
                                      (one) => one.entry_id === item.entry_id,
                                  ),
                          ),
                      ],
            );
            setLast({ page, hasMore: page * found.size < found.total_count });
        });
    useFocusEffect(useCallback(() => void load(1), []));

    return (
        <Screen
            title="받고 쓴 내역"
            subtitle="사용 예약한 혜택은 결제하면 사용 완료로 바뀌어요."
            onBack={() =>
                router.canGoBack()
                    ? router.back()
                    : router.replace('/me/benefits')
            }
        >
            {entries?.length === 0 ? (
                <Note title="받거나 쓴 혜택이 없어요." />
            ) : null}
            {entries?.length ? (
                <Rows
                    items={entries.map((entry) => {
                        const { title, amount } = describeEntry(entry);
                        const at = new Date(entry.occurred_at);
                        return [
                            `${title}\n${at.toLocaleString('ko-KR', { dateStyle: 'medium', timeStyle: 'short' })}`,
                            amount,
                        ];
                    })}
                />
            ) : null}
            {error ? (
                <>
                    <Failure>{error}</Failure>
                    <Button
                        kind="soft"
                        title="다시 불러오기"
                        onPress={() => load(last.page + 1)}
                    />
                </>
            ) : busy ? (
                <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
            ) : last.hasMore ? (
                <Button
                    kind="soft"
                    title="더 보기"
                    onPress={() => load(last.page + 1)}
                />
            ) : null}
        </Screen>
    );
}
