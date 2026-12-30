import { Button, color, Failure, Note, Screen, useTask, Text } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import {
    ActivityIndicator,
    Pressable,
    StyleSheet,
    View,
} from 'react-native';

import { MainBar } from '../../../features/entry/main-bar';
import {
    listTrips,
    type Trip,
    type TripFilter,
} from '../../../features/pay/api';
import { won } from '../../../features/pay/fare';

const FILTERS: [TripFilter, string][] = [
    ['ALL', '전체'],
    ['COMPLETED', '이용'],
    ['CANCELED', '취소'],
];
const CANCELED = {
    CANCELED: '취소',
    UNMATCHED: '배차 안 됨',
    NO_SHOW: '미탑승',
};

function describe(trip: Trip): string {
    if (trip.share_status === 'UNPAID') return '미결제';
    if (trip.share_status === 'PAID') return won(trip.my_paid_amount_krw);
    if (trip.share_status === 'VOIDED') return '청구 취소';
    return trip.call_status === 'COMPLETED'
        ? '정산 중'
        : CANCELED[trip.call_status];
}

export default function Trips() {
    const router = useRouter();
    const [filter, setFilter] = useState<TripFilter>('ALL');
    const [trips, setTrips] = useState<Trip[] | null>(null);
    const [last, setLast] = useState({ page: 0, hasMore: false });
    const { busy, error, run } = useTask();
    const load = (page: number) =>
        run(async () => {
            const found = await listTrips(filter, page);
            setTrips((old) =>
                page === 1
                    ? found.items
                    : [
                          ...(old ?? []),
                          ...found.items.filter(
                              (item) =>
                                  !old?.some(
                                      (one) => one.call_id === item.call_id,
                                  ),
                          ),
                      ],
            );
            setLast({ page, hasMore: page * found.size < found.total_count });
        });
    useFocusEffect(useCallback(() => void load(1), [filter]));
    const choose = (next: TripFilter) => {
        if (next === filter) return;
        setTrips(null);
        setLast({ page: 0, hasMore: false });
        setFilter(next);
    };

    return (
        <Screen
            title="이용 내역"
            subtitle="아직 내지 않은 요금이 맨 위에 보여요."
            onBack={() =>
                router.canGoBack() ? router.back() : router.replace('/me')
            }
            bar={<MainBar active="이용 내역" />}
        >
            <View style={styles.filters}>
                {FILTERS.map(([code, name]) => (
                    <Button
                        key={code}
                        small
                        kind={filter === code ? 'primary' : 'soft'}
                        title={name}
                        disabled={busy}
                        onPress={() => choose(code)}
                    />
                ))}
            </View>
            {trips?.length === 0 ? <Note title="이용 내역이 없어요." /> : null}
            {trips?.map((trip) => {
                const isUnpaid = trip.share_status === 'UNPAID';
                const { trip_id } = trip;
                return (
                    <Pressable
                        key={trip.call_id}
                        disabled={!trip_id}
                        accessibilityRole="button"
                        accessibilityHint={
                            isUnpaid
                                ? '누르면 요금을 확인하고 결제할 수 있어요'
                                : trip.share_status
                                  ? '누르면 영수증을 볼 수 있어요'
                                  : '누르면 이용 상세를 볼 수 있어요'
                        }
                        style={[styles.trip, isUnpaid ? styles.unpaid : null]}
                        onPress={() =>
                            trip_id &&
                            router.push({
                                // 영수증은 요금이 정해진 뒤에 생긴다
                                pathname: trip.share_status
                                    ? '/me/trips/[tripId]'
                                    : '/me/trips/[tripId]/detail',
                                params: { tripId: trip_id },
                            })
                        }
                    >
                        <View style={styles.line}>
                            <Text style={styles.sub}>
                                {trip.started_at
                                    ? new Date(trip.started_at).toLocaleString(
                                          'ko-KR',
                                          {
                                              dateStyle: 'medium',
                                              timeStyle: 'short',
                                          },
                                      )
                                    : '출발 전'}
                            </Text>
                            <Text
                                style={[
                                    styles.amount,
                                    isUnpaid ? { color: color.bad } : null,
                                ]}
                            >
                                {describe(trip)}
                            </Text>
                        </View>
                        <Text style={styles.name}>
                            {[trip.origin_name, trip.destination_name]
                                .filter(Boolean)
                                .join(' → ')}
                        </Text>
                        {trip.trip_no ? (
                            <Text style={styles.sub}>{trip.trip_no}</Text>
                        ) : null}
                    </Pressable>
                );
            })}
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
    filters: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
    trip: {
        padding: 16,
        gap: 6,
        borderWidth: 1,
        borderColor: color.line,
        borderRadius: 12,
    },
    unpaid: { borderColor: color.bad },
    line: { flexDirection: 'row', justifyContent: 'space-between', gap: 12 },
    name: { fontSize: 15, fontWeight: '600', color: color.ink },
    amount: { fontSize: 15, fontWeight: '700', color: color.ink },
    sub: { fontSize: 13, color: color.sub },
});
