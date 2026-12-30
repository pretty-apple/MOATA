import { Button, color, Failure, Note, Screen, useTask, Text } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import {
    ActivityIndicator,
    Pressable,
    StyleSheet,
    View,
} from 'react-native';

import { type Case, listCases } from '../../../features/support/api';
import { nameCategory, STATUS } from '../../../features/support/support';

/** 내가 보낸 문의, 신고, 분실물. 최근에 보낸 것이 위에 있다. */
export default function SupportScreen() {
    const router = useRouter();
    const [cases, setCases] = useState<Case[] | null>(null);
    const [last, setLast] = useState({ page: 0, hasMore: false });
    const { busy, error, run } = useTask();
    const load = (page: number) =>
        run(async () => {
            const found = await listCases(page);
            setCases((old) => {
                const kept = page === 1 ? [] : (old ?? []);
                const isNew = (item: Case) =>
                    !kept.some((one) => one.case_id === item.case_id);
                return [...kept, ...found.items.filter(isNew)];
            });
            setLast({ page, hasMore: page * found.size < found.total_count });
        });
    useFocusEffect(useCallback(() => void load(1), []));

    return (
        <Screen
            title="문의"
            subtitle="특정 운행에 관한 문의는 이용 내역에서 그 운행을 골라 보내면 더 빨리 확인할 수 있어요."
            onBack={() =>
                router.canGoBack() ? router.back() : router.replace('/me')
            }
            footer={
                <Button
                    title="문의하기"
                    onPress={() => router.push('/me/support/new')}
                />
            }
        >
            {cases?.length === 0 ? <Note title="보낸 문의가 없어요." /> : null}
            {cases?.map((one) => (
                <Pressable
                    key={one.case_id}
                    accessibilityRole="button"
                    accessibilityHint="누르면 보낸 내용과 답변을 볼 수 있어요"
                    style={styles.item}
                    onPress={() =>
                        router.push({
                            pathname: '/me/support/[caseId]',
                            params: { caseId: one.case_id },
                        })
                    }
                >
                    <View style={styles.line}>
                        <Text style={styles.name}>
                            {nameCategory(one.category)}
                        </Text>
                        <Text style={styles.name}>{STATUS[one.status]}</Text>
                    </View>
                    <Text style={styles.sub}>
                        {`${one.case_no} · ${new Date(one.created_at).toLocaleString('ko-KR', { dateStyle: 'medium', timeStyle: 'short' })}`}
                    </Text>
                </Pressable>
            ))}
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

const styles = StyleSheet.create({
    item: {
        padding: 16,
        gap: 6,
        borderWidth: 1,
        borderColor: color.line,
        borderRadius: 12,
    },
    line: { flexDirection: 'row', justifyContent: 'space-between', gap: 12 },
    name: { flexShrink: 1, fontSize: 15, fontWeight: '700', color: color.ink },
    sub: { fontSize: 13, color: color.sub },
});
