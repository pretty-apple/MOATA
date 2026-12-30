import {
    Button,
    color,
    Failure,
    Note,
    Rows,
    Screen,
    useIdempotencyKey,
    useTask,
    Text,
} from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import {
    createCoupon,
    getWallet,
    type Wallet,
} from '../../../features/benefits/api';
import {
    COUPON_STATE,
    describeCondition,
    koreanDate,
    point,
} from '../../../features/benefits/benefits';
import { won } from '../../../features/pay/fare';

/** P19-4 쿠폰·포인트. */
export default function Benefits() {
    const router = useRouter();
    const [wallet, setWallet] = useState<Wallet | null>(null);
    const [message, setMessage] = useState('');
    const loading = useTask();
    const receiving = useTask();
    const keyOf = useIdempotencyKey();

    const read = async () => setWallet(await getWallet());
    const load = () => loading.run(read);
    useFocusEffect(useCallback(() => void load(), []));

    const handleReceive = () =>
        receiving.run(async () => {
            setMessage('');
            await createCoupon(keyOf('FIRST_POOL'));
            setMessage('쿠폰을 받았어요.');
            await read();
        });

    return (
        <Screen
            title="쿠폰·포인트"
            onBack={() =>
                router.canGoBack() ? router.back() : router.replace('/me')
            }
        >
            {message ? (
                <Text role="status" style={styles.done}>
                    {message}
                </Text>
            ) : null}
            {loading.error ? (
                <>
                    <Failure>{loading.error}</Failure>
                    <Button kind="soft" title="다시 불러오기" onPress={load} />
                </>
            ) : null}
            {wallet ? (
                <>
                    <Rows
                        items={[
                            ['쓸 수 있는 포인트', point(wallet.point_balance)],
                            [
                                '한 번에 쓸 수 있는 포인트',
                                point(wallet.usable_point_limit),
                            ],
                        ]}
                    />
                    <Text accessibilityRole="header" style={styles.heading}>
                        내 쿠폰
                    </Text>
                    {wallet.coupons.map((coupon) => {
                        const isUsable = coupon.status === 'AVAILABLE';
                        return (
                            <View
                                key={coupon.coupon_id}
                                style={[
                                    styles.coupon,
                                    isUsable ? null : styles.off,
                                ]}
                            >
                                <View style={styles.line}>
                                    <Text style={styles.name}>
                                        {coupon.name}
                                    </Text>
                                    <Text style={styles.name}>
                                        {won(coupon.amount_krw)}
                                    </Text>
                                </View>
                                <Text style={styles.sub}>
                                    {[
                                        COUPON_STATE[coupon.status],
                                        `${koreanDate(coupon.expires_at)}까지`,
                                        describeCondition(coupon.condition),
                                    ]
                                        .filter(Boolean)
                                        .join(' · ')}
                                </Text>
                            </View>
                        );
                    })}
                    {wallet.coupons.length ? null : (
                        <>
                            <Note title="첫 같이 타기 쿠폰 2,000원">
                                다른 일행과 처음 같이 탈 때 쓸 수 있어요. 이미
                                같이 탄 적이 있으면 받을 수 없어요.
                            </Note>
                            <Failure>{receiving.error}</Failure>
                            <Button
                                title="쿠폰 받기"
                                busy={receiving.busy}
                                onPress={handleReceive}
                            />
                        </>
                    )}
                    <Button
                        kind="soft"
                        title="받고 쓴 내역"
                        onPress={() => router.push('/me/benefits/history')}
                    />
                </>
            ) : loading.busy ? (
                <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
            ) : null}
        </Screen>
    );
}

const styles = StyleSheet.create({
    heading: {
        marginTop: 8,
        fontSize: 17,
        fontWeight: '700',
        color: color.ink,
    },
    coupon: {
        padding: 16,
        gap: 6,
        borderWidth: 1,
        borderColor: color.line,
        borderRadius: 12,
    },
    off: { backgroundColor: color.canvas },
    line: { flexDirection: 'row', justifyContent: 'space-between', gap: 12 },
    name: { fontSize: 15, fontWeight: '700', color: color.ink },
    sub: { fontSize: 13, color: color.sub },
    done: { fontSize: 15, fontWeight: '700', color: color.ink },
});
