import { Button, color, Failure, Note, Screen, useTask } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import {
    ActivityIndicator,
    Pressable,
    StyleSheet,
    Text,
    View,
} from 'react-native';

import {
    listReservations,
    type Reservation,
} from '../../../features/reservation/api';
import { STATUS, UPCOMING } from '../../../features/reservation/reservation';
import { PATHS } from '../../../features/ride-request/handoff';

/** 예약은 오늘 탈 것만 받으므로 예정된 예약은 첫 쪽에 다 들어온다. */
async function listUpcoming(): Promise<Reservation[]> {
    const pages = await Promise.all(
        UPCOMING.map((status) => listReservations(1, status)),
    );
    return pages
        .flatMap((page) => page.items)
        .sort((a, b) => Date.parse(a.scheduled_at) - Date.parse(b.scheduled_at));
}

/** 시간 예약 목록. 예정된 예약을 먼저 보여 준다. */
export default function ReservationsScreen() {
    const router = useRouter();
    const [isAll, setIsAll] = useState(false);
    const [items, setItems] = useState<Reservation[] | null>(null);
    const [last, setLast] = useState({ page: 0, hasMore: false });
    const { busy, error, run } = useTask();

    const load = (page: number) =>
        run(async () => {
            if (!isAll) return setItems(await listUpcoming());
            const found = await listReservations(page);
            setItems((old) => {
                const kept = page === 1 ? [] : (old ?? []);
                const isNew = (item: Reservation) =>
                    !kept.some((r) => r.reservation_id === item.reservation_id);
                return [...kept, ...found.items.filter(isNew)];
            });
            setLast({ page, hasMore: page * found.size < found.total_count });
        });
    useFocusEffect(useCallback(() => void load(1), [isAll]));
    const choose = (next: boolean) => {
        if (next === isAll) return;
        setItems(null);
        setLast({ page: 0, hasMore: false });
        setIsAll(next);
    };

    return (
        <Screen
            title="시간 예약"
            onBack={() =>
                router.canGoBack() ? router.back() : router.replace('/me')
            }
            footer={
                <Button
                    title="새로 예약하기"
                    onPress={() => router.push(PATHS.route)}
                />
            }
        >
            <View style={styles.tabs}>
                {[false, true].map((one) => (
                    <Button
                        key={String(one)}
                        small
                        kind={isAll === one ? 'primary' : 'soft'}
                        title={one ? '전체' : '예정'}
                        disabled={busy}
                        onPress={() => choose(one)}
                    />
                ))}
            </View>
            {items?.length === 0 ? (
                <Note
                    title={
                        isAll ? '예약한 적이 없어요.' : '예정된 예약이 없어요.'
                    }
                />
            ) : null}
            {items?.map((one) => (
                <Pressable
                    key={one.reservation_id}
                    accessibilityRole="button"
                    accessibilityHint="누르면 예약을 보고 바꾸거나 취소할 수 있어요"
                    style={styles.item}
                    onPress={() =>
                        router.push({
                            pathname: '/me/reservations/[reservationId]',
                            params: { reservationId: one.reservation_id },
                        })
                    }
                >
                    <View style={styles.line}>
                        <Text style={styles.name}>
                            {new Date(one.scheduled_at).toLocaleString('ko-KR', {
                                dateStyle: 'medium',
                                timeStyle: 'short',
                            })}
                        </Text>
                        <Text style={styles.name}>{STATUS[one.status]}</Text>
                    </View>
                    <Text style={styles.sub}>
                        {`${one.origin.name} → ${one.destination.name}`}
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
                <ActivityIndicator accessibilityLabel="불러오는 중" />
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
    tabs: { flexDirection: 'row', gap: 8 },
    item: {
        padding: 16,
        gap: 6,
        borderWidth: 1,
        borderColor: color.line,
        borderRadius: 12,
    },
    line: { flexDirection: 'row', justifyContent: 'space-between', gap: 12 },
    name: { fontSize: 15, fontWeight: '700', color: color.ink },
    sub: { fontSize: 14, color: color.sub },
});
