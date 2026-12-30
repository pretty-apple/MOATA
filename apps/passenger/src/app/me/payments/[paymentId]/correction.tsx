import {
    Button,
    color,
    Failure,
    Field,
    Note,
    Rows,
    Screen,
    useIdempotencyKey,
    useTask,
    Text,
} from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet } from 'react-native';

import {
    getPaymentReceipt,
    type PaymentReceipt,
    reportOnSitePayment,
} from '../../../../features/pay/api';
import { won } from '../../../../features/pay/fare';
import {
    readAmount,
    readPaidAt,
    toKoreanFields,
} from '../../../../features/pay/tasks';

export default function CorrectionScreen() {
    const { paymentId } = useLocalSearchParams<{ paymentId: string }>();
    return <Correction key={paymentId} paymentId={paymentId} />;
}

/** 앱으로 냈는데 기사에게 현장에서도 냈다는 신고(P13-2). 돈은 사람이 확인한 뒤에 움직인다. */
function Correction({ paymentId }: { paymentId: string }) {
    const router = useRouter();
    const [receipt, setReceipt] = useState<PaymentReceipt | null>(null);
    const [amount, setAmount] = useState('');
    const [date, setDate] = useState('');
    const [time, setTime] = useState('');
    const loading = useTask();
    const sending = useTask();
    const keyOf = useIdempotencyKey();

    const load = () =>
        loading.run(async () => {
            const found = await getPaymentReceipt(paymentId);
            // 현장 결제는 보통 내릴 때 한다. 다르면 고쳐 적는다
            const guess = toKoreanFields(found.alighted_at ?? found.approved_at);
            setReceipt(found);
            setDate((old) => old || guess.date);
            setTime((old) => old || guess.time);
        });
    useFocusEffect(useCallback(() => void load(), [paymentId]));

    const paid = readAmount(amount);
    const paidAt = readPaidAt(date, time);
    const handleSend = () =>
        sending.run(async () => {
            if (!paid || !paidAt) return;
            const body = { on_site_paid_at: paidAt, on_site_amount_krw: paid };
            const task = await reportOnSitePayment(
                paymentId,
                body,
                keyOf(body),
            );
            router.replace({
                pathname: '/me/payment-tasks/[taskId]',
                params: { taskId: task.task_id },
            });
        });

    return (
        <Screen
            title="현장에서도 결제했어요"
            subtitle="앱과 현장에서 두 번 냈는지 확인해 드려요."
            onBack={() =>
                router.canGoBack() ? router.back() : router.replace('/me/trips')
            }
            footer={
                receipt ? (
                    <>
                        <Failure>{sending.error}</Failure>
                        <Button
                            title="확인 요청하기"
                            busy={sending.busy}
                            disabled={!paid || !paidAt}
                            onPress={handleSend}
                        />
                    </>
                ) : null
            }
        >
            {loading.error ? (
                <>
                    <Failure>{loading.error}</Failure>
                    <Button kind="soft" title="다시 불러오기" onPress={load} />
                </>
            ) : null}
            {!receipt && loading.busy ? (
                <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
            ) : null}
            {receipt ? (
                <>
                    <Rows
                        items={[
                            ['운행 번호', receipt.trip_no],
                            ['앱으로 낸 금액', won(receipt.paid_amount_krw)],
                            ['결제한 카드', receipt.method_label ?? '-'],
                        ]}
                    />
                    <Field
                        label="현장에서 낸 금액 (원)"
                        value={amount}
                        onChangeText={setAmount}
                        keyboardType="number-pad"
                        placeholder="12,000"
                        editable={!sending.busy}
                        hint={
                            amount && !paid
                                ? '1원부터 1,000만 원까지 숫자로 적어 주세요.'
                                : undefined
                        }
                    />
                    <Field
                        label="현장에서 낸 날짜"
                        value={date}
                        onChangeText={setDate}
                        keyboardType="numbers-and-punctuation"
                        placeholder="2026-12-28"
                        editable={!sending.busy}
                    />
                    <Field
                        label="현장에서 낸 시각"
                        value={time}
                        onChangeText={setTime}
                        keyboardType="numbers-and-punctuation"
                        placeholder="18:30"
                        editable={!sending.busy}
                        hint={
                            date && time && !paidAt
                                ? '날짜는 2026-12-28, 시각은 18:30처럼 적어 주세요.'
                                : undefined
                        }
                    />
                    <Note title="바로 환불되지는 않아요">
                        담당자가 확인한 뒤 두 번 낸 것이 맞으면 앱 결제를 취소해 드려요. 이 운행에 쓴 쿠폰과 포인트는 돌려드리지 않아요.
                    </Note>
                    <Text style={styles.sub}>
                        현장에서 받은 영수증이 있으면 확인이 끝날 때까지 보관해
                        주세요.
                    </Text>
                </>
            ) : null}
        </Screen>
    );
}

const styles = StyleSheet.create({
    sub: { fontSize: 13, lineHeight: 19, color: color.sub },
});
