import {
    Button,
    Check,
    color,
    Failure,
    Field,
    Note,
    Screen,
    useIdempotencyKey,
    useTask,
    Text,
} from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet } from 'react-native';

import {
    type CallBenefits,
    changeCallBenefits,
    type Coupon,
    getCallBenefits,
    getWallet,
} from '../../../features/benefits/api';
import {
    isSame,
    koreanDate,
    listChoices,
    point,
    readPoint,
} from '../../../features/benefits/benefits';
import { won } from '../../../features/pay/fare';

export default function CallBenefitsScreen() {
    const { callId } = useLocalSearchParams<{ callId: string }>();
    return <ChangeBenefits key={callId} callId={callId} />;
}

/** 호출한 뒤 쓸 혜택을 바꾼다. 여기서는 잡아 두기만 하고, 결제할 때 한 번 쓴다. */
function ChangeBenefits({ callId }: { callId: string }) {
    const router = useRouter();
    const [saved, setSaved] = useState<CallBenefits | null>(null);
    const [coupons, setCoupons] = useState<Coupon[]>([]);
    const [couponId, setCouponId] = useState<string | null>(null);
    const [text, setText] = useState('');
    const [message, setMessage] = useState('');
    const loading = useTask();
    const saving = useTask();
    const keyOf = useIdempotencyKey();

    const read = async () => {
        const [now, wallet] = await Promise.all([
            getCallBenefits(callId),
            getWallet(),
        ]);
        setSaved(now);
        setCoupons(listChoices(wallet.coupons, now.coupon_id));
        setCouponId(now.coupon_id);
        setText(now.point_amount ? String(now.point_amount) : '');
    };
    const load = () => loading.run(read);
    useFocusEffect(useCallback(() => void load(), [callId]));

    const amount = saved && readPoint(text, saved.usable_point_limit);
    const choice =
        amount === null ? null : { coupon_id: couponId, point_amount: amount };
    const canSave = saved && choice && !isSame(choice, saved);
    const handleSave = () =>
        saving.run(async () => {
            if (!saved || !choice) return;
            setMessage('');
            // A→B→A로 되돌릴 때 옛 응답을 받지 않도록 지금 저장된 값도 키에 넣는다
            const key = keyOf([
                saved.coupon_id,
                saved.point_amount,
                choice,
            ]);
            await changeCallBenefits(callId, choice, key);
            setMessage(
                choice.coupon_id || choice.point_amount
                    ? '이 호출에 쓸 혜택을 저장했어요.'
                    : '이 호출에는 혜택을 쓰지 않아요.',
            );
            await read();
        });

    const canChange = saved?.is_applicable && saved.is_changeable;
    return (
        <Screen
            title="쿠폰·포인트 바꾸기"
            subtitle={
                canChange
                    ? '내 요금에서만 빠지고, 결제할 때 한 번 써요.'
                    : undefined
            }
            onBack={() =>
                router.canGoBack()
                    ? router.back()
                    : router.replace({
                          pathname: '/calls/[callId]',
                          params: { callId },
                      })
            }
            footer={
                canChange ? (
                    <>
                        <Failure>{saving.error}</Failure>
                        <Button
                            title="저장하기"
                            busy={saving.busy}
                            disabled={!canSave}
                            onPress={handleSave}
                        />
                    </>
                ) : null
            }
        >
            {message && !canSave ? (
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
            {!saved && loading.busy ? (
                <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
            ) : null}
            {saved && !saved.is_changeable ? (
                <Note title="이제 바꿀 수 없어요">
                    이미 끝난 호출이에요. 낼 요금은 이용 내역에서 확인해 주세요.
                </Note>
            ) : saved && !saved.is_applicable ? (
                <Note title="이 호출에는 쓸 수 없어요">
                    쿠폰과 포인트는 앱으로 결제하는 같이 타기에만 쓸 수 있어요.
                </Note>
            ) : null}
            {saved && canChange ? (
                <>
                    <Text accessibilityRole="header" style={styles.heading}>
                        쿠폰
                    </Text>
                    <Check
                        label="쿠폰 쓰지 않기"
                        checked={!couponId}
                        disabled={saving.busy}
                        onChange={() => setCouponId(null)}
                    />
                    {coupons.map((coupon) => (
                        <Check
                            key={coupon.coupon_id}
                            label={`${coupon.name} ${won(coupon.amount_krw)} · ${koreanDate(coupon.expires_at)}까지`}
                            checked={couponId === coupon.coupon_id}
                            disabled={saving.busy}
                            onChange={() => setCouponId(coupon.coupon_id)}
                        />
                    ))}
                    {coupons.length ? null : (
                        <Text style={styles.sub}>쓸 수 있는 쿠폰이 없어요.</Text>
                    )}
                    <Field
                        label={`포인트 (최대 ${point(saved.usable_point_limit)})`}
                        value={text}
                        onChangeText={setText}
                        keyboardType="number-pad"
                        placeholder="0"
                        editable={!saving.busy && saved.usable_point_limit > 0}
                        hint={
                            amount === null
                                ? `0부터 ${saved.usable_point_limit.toLocaleString('ko-KR')}까지 숫자로 적어 주세요.`
                                : undefined
                        }
                        right={
                            <Button
                                small
                                kind="soft"
                                title="모두 쓰기"
                                disabled={
                                    saving.busy || !saved.usable_point_limit
                                }
                                onPress={() =>
                                    setText(String(saved.usable_point_limit))
                                }
                            />
                        }
                    />
                    <Text style={styles.sub}>
                        요금보다 많이 고른 포인트는 정산할 때 돌려드려요.
                    </Text>
                </>
            ) : null}
        </Screen>
    );
}

const styles = StyleSheet.create({
    heading: { fontSize: 17, fontWeight: '700', color: color.ink },
    done: { fontSize: 15, fontWeight: '700', color: color.ink },
    sub: { fontSize: 13, lineHeight: 19, color: color.sub },
});
