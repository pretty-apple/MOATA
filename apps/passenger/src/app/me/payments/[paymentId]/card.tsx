import {
    Button,
    Check,
    color,
    Failure,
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
    type Card,
    changeCard,
    getPayment,
    listCards,
    type PaymentResult,
} from '../../../../features/pay/api';
import { nameCard } from '../../../../features/pay/cards';
import { won } from '../../../../features/pay/fare';

export default function ChangeCardScreen() {
    const { paymentId } = useLocalSearchParams<{ paymentId: string }>();
    return <ChangeCard key={paymentId} paymentId={paymentId} />;
}

/** 결제를 마친 뒤 다른 카드로 바꾼다(P15-3). 접수하면 결과 화면으로 간다. */
function ChangeCard({ paymentId }: { paymentId: string }) {
    const router = useRouter();
    const [payment, setPayment] = useState<PaymentResult | null>(null);
    const [cards, setCards] = useState<Card[]>([]);
    const [chosen, setChosen] = useState('');
    const loading = useTask();
    const changing = useTask();
    const keyOf = useIdempotencyKey();

    const load = () =>
        loading.run(async () => {
            const [found, mine] = await Promise.all([
                getPayment(paymentId),
                listCards(),
            ]);
            setPayment(found);
            setCards(mine);
            setChosen((old) =>
                mine.some((card) => card.method_id === old) ? old : '',
            );
        });
    useFocusEffect(useCallback(() => void load(), [paymentId]));

    const isUsed = (card: Card) =>
        payment?.method_label === `${card.card_company} ${card.last_four}`;
    const canChange = payment?.status === 'APPROVED';
    const hasOther = cards.some((card) => !isUsed(card));
    const handleChange = () =>
        changing.run(async () => {
            const task = await changeCard(paymentId, chosen, keyOf(chosen));
            // 뒤로 가면 이 화면이 아니라 영수증이 나와야 두 번 신청하지 않는다
            router.replace({
                pathname: '/me/payment-tasks/[taskId]',
                params: { taskId: task.task_id },
            });
        });

    return (
        <Screen
            title="다른 카드로 바꾸기"
            subtitle={
                canChange
                    ? '새 카드로 승인된 뒤에 이전 결제를 취소해요.'
                    : undefined
            }
            onBack={() =>
                router.canGoBack() ? router.back() : router.replace('/me/trips')
            }
            footer={
                canChange && hasOther ? (
                    <>
                        <Failure>{changing.error}</Failure>
                        <Button
                            title={`${won(payment.amount_krw)} 이 카드로 바꾸기`}
                            busy={changing.busy}
                            disabled={!chosen}
                            onPress={handleChange}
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
            {!payment && loading.busy ? (
                <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
            ) : null}
            {payment && !canChange ? (
                <Note title="카드를 바꿀 수 없어요">
                    결제가 끝난 요금만 다른 카드로 바꿀 수 있어요.
                </Note>
            ) : null}
            {canChange ? (
                <>
                    <Rows
                        items={[
                            ['결제한 금액', won(payment.amount_krw)],
                            ['지금 카드', payment.method_label ?? '-'],
                        ]}
                    />
                    <Text accessibilityRole="header" style={styles.heading}>
                        바꿀 카드
                    </Text>
                    {cards.map((card) => (
                        <Check
                            key={card.method_id}
                            label={`${nameCard(card)}${isUsed(card) ? ' · 지금 카드' : ''}`}
                            checked={chosen === card.method_id}
                            disabled={changing.busy || isUsed(card)}
                            onChange={() => setChosen(card.method_id)}
                        />
                    ))}
                    {hasOther ? null : (
                        <Text style={styles.sub}>
                            바꿀 카드가 없어요. 먼저 다른 카드를 등록해 주세요.
                        </Text>
                    )}
                    <Button
                        kind="soft"
                        title="카드 추가·관리"
                        disabled={changing.busy}
                        onPress={() => router.push('/me/pay')}
                    />
                    <Text style={styles.sub}>
                        바꾸는 동안 두 카드에 모두 결제된 것처럼 보일 수 있어요.
                        새 카드가 승인되지 않으면 처음 결제가 그대로 남아요.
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
