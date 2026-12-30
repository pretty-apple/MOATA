import { Button, color, Failure, Rows, Screen, useTask, Text } from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet } from 'react-native';

import {
    getPartyBreakdown,
    getPartyOrder,
    type PartyBreakdown,
    type PartyOrder,
} from '../../../features/pay/api';
import {
    buildPartyRows,
    buildPartySegmentRows,
    won,
} from '../../../features/pay/fare';

const STATUS: Record<PartyOrder['status'], string> = {
    ESTIMATED: '요금 확인 중',
    FINALIZED: '요금 확정',
    BILLED: '청구함',
    VOIDED: '청구 취소',
};

export default function PartyOrderScreen() {
    const { orderId } = useLocalSearchParams<{ orderId: string }>();
    return <PartyFare key={orderId} orderId={orderId} />;
}

/** 우리 일행이 함께 낼 요금과 계산 근거. 다른 일행의 금액은 보여 주지 않는다. */
function PartyFare({ orderId }: { orderId: string }) {
    const router = useRouter();
    const [data, setData] = useState<{
        order: PartyOrder;
        breakdown: PartyBreakdown;
    } | null>(null);
    const { error, run } = useTask();
    const load = () =>
        run(async () => {
            const [order, breakdown] = await Promise.all([
                getPartyOrder(orderId),
                getPartyBreakdown(orderId),
            ]);
            setData({ order, breakdown });
        });
    useFocusEffect(useCallback(() => void load(), [orderId]));

    return (
        <Screen
            title="우리 일행 요금"
            onBack={() =>
                router.canGoBack() ? router.back() : router.replace('/me/trips')
            }
        >
            {error ? (
                <>
                    <Failure>{error}</Failure>
                    <Button kind="soft" title="다시 불러오기" onPress={load} />
                </>
            ) : !data ? (
                <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
            ) : null}
            {data ? (
                <>
                    <Rows
                        items={[
                            ...buildPartyRows(data.breakdown),
                            [
                                '일행 요금 상한',
                                data.order.agreed_cap_krw === null
                                    ? '없음'
                                    : won(data.order.agreed_cap_krw),
                            ],
                            [
                                '상태',
                                `${STATUS[data.order.status]}${data.order.billed_at ? `\n${new Date(data.order.billed_at).toLocaleString('ko-KR', { dateStyle: 'medium', timeStyle: 'short' })}` : ''}`,
                            ],
                        ]}
                    />
                    <Text accessibilityRole="header" style={styles.heading}>
                        구간별 계산
                    </Text>
                    <Rows
                        items={buildPartySegmentRows(data.breakdown.segments)}
                    />
                    <Text style={styles.sub}>
                        구간 요금을 그때 탄 사람 수로 나눈 뒤 우리 일행의 몫만
                        더했어요. 쿠폰과 포인트는 각자의 요금에서 빠져요.
                    </Text>
                </>
            ) : null}
        </Screen>
    );
}

const styles = StyleSheet.create({
    heading: { fontSize: 17, fontWeight: '700', color: color.ink },
    sub: { fontSize: 13, lineHeight: 19, color: color.sub },
});
