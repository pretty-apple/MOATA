import {
    Amount,
    Button,
    Check,
    color,
    Failure,
    Heading,
    type IconName,
    InField,
    LinkRow,
    Note,
    Rows,
    Screen,
    size,
    useTask,
    Text,
} from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import { MainBar } from '../../../features/entry/main-bar';
import {
    type Adjustment,
    type Breakdown,
    type Card,
    getBreakdown,
    getPayment,
    getPaymentReceipt,
    getTripReceipt,
    listAdjustments,
    listCards,
    listPartyShares,
    type PartyShare,
    type PaymentReceipt,
    type TripReceipt,
} from '../../../features/pay/api';
import { nameCard } from '../../../features/pay/cards';
import {
    buildSegmentRows,
    buildShareRows,
    findApproved,
    getPayState,
    PARTY_STATE,
    type Row,
    splitRule,
    won,
} from '../../../features/pay/fare';
import {
    canChangeCard,
    canReport,
    describeState,
    listLatest,
    TASK_NAME,
} from '../../../features/pay/tasks';
import { usePayment } from '../../../features/pay/usePayment';

type Loaded = {
    receipt: TripReceipt;
    breakdown: Breakdown;
    party: PartyShare[];
    cards: Card[];
    paid: PaymentReceipt | null;
    adjustments: Adjustment[];
};

const at = (time: string | null) =>
    time
        ? new Date(time).toLocaleString('ko-KR', {
              dateStyle: 'medium',
              timeStyle: 'short',
          })
        : '-';
const ADJUSTED: Record<string, string> = {
    REFUND: '환불',
    CARD_CHANGE: '카드 변경',
    DUPLICATE_CORRECTION: '중복 결제 취소',
    COUPON_RESTORE: '쿠폰 돌려받음',
    POINT_RESTORE: '포인트 돌려받음',
};
const TITLE = {
    UNPAID: '내 요금을 확인해 주세요',
    RETRY: '결제를 확인해 주세요',
    CHECKING: '결제 결과를 확인하고 있어요',
    HELD: '요금을 확인하고 있어요',
    PAID: '이용 영수증',
    VOIDED: '청구가 취소됐어요',
};

const SHARE_ICON: Record<string, IconName> = {
    '탄 구간의 내 몫': 'wallet',
    '제안 비율로 나눈 내 몫': 'wallet',
    쿠폰: 'coupon',
    포인트: 'point',
};

/** 확인 중인 결제가 있으면 결제사에 다시 물은 뒤의 영수증을 준다. */
async function readReceipt(tripId: string): Promise<TripReceipt> {
    const receipt = await getTripReceipt(tripId);
    const last = receipt.payments.at(-1);
    if (last?.status !== 'CHECKING') return receipt;
    const { status } = await getPayment(last.payment_id);
    return status === 'CHECKING' ? receipt : getTripReceipt(tripId);
}

async function read(tripId: string): Promise<Loaded> {
    const receipt = await readReceipt(tripId);
    const approved = findApproved(receipt.payments);
    const [breakdown, party, cards, paid, ...adjusted] = await Promise.all([
        getBreakdown(receipt.share_id),
        listPartyShares(receipt.order_id),
        receipt.status === 'UNPAID' ? listCards() : [],
        approved ? getPaymentReceipt(approved.payment_id) : null,
        // 카드를 바꾸기 전 결제에서 돌려받은 돈도 보여 준다
        ...receipt.payments
            .filter((p) => p.status === 'APPROVED')
            .map((p) => listAdjustments(p.payment_id)),
    ]);
    return {
        receipt,
        breakdown,
        party,
        cards,
        paid,
        adjustments: adjusted.flat(),
    };
}

/** 내지 않았으면 분담금 확인과 결제(P13, P14), 냈으면 영수증(P15). */
export default function TripFare() {
    const router = useRouter();
    const { tripId } = useLocalSearchParams<{ tripId: string }>();
    const [data, setData] = useState<Loaded | null>(null);
    const [chosen, setChosen] = useState('');
    const [showsSegments, setShowsSegments] = useState(false);
    const [result, setResult] = useState({
        message: '',
        failure: '',
        isApproved: false,
    });
    const loading = useTask();
    const paying = useTask();
    const pay = usePayment();

    const refresh = async () => {
        const next = await read(tripId);
        setData(next);
        setChosen((old) =>
            next.cards.some((c) => c.method_id === old)
                ? old
                : (next.cards[0]?.method_id ?? ''),
        );
    };
    const load = () => loading.run(refresh);
    useFocusEffect(useCallback(() => void load(), [tripId]));

    const handlePay = ({ receipt }: Loaded) =>
        paying.run(async () => {
            setResult({ message: '', failure: '', isApproved: false });
            try {
                setResult(
                    await pay(
                        receipt.share_id,
                        chosen || null,
                        receipt.payable_krw,
                    ),
                );
            } finally {
                await refresh().catch(() => {});
            }
        });

    const back = () =>
        router.canGoBack() ? router.back() : router.replace('/me/trips');
    if (!data)
        return (
            <Screen
                title="요금 확인"
                onBack={back}
                bar={<MainBar active="이용 내역" />}
            >
                {loading.error ? (
                    <>
                        <Failure>{loading.error}</Failure>
                        <Button
                            kind="soft"
                            title="다시 불러오기"
                            onPress={load}
                        />
                    </>
                ) : (
                    <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
                )}
            </Screen>
        );

    const { receipt, breakdown, party, cards, paid, adjustments } = data;
    const state = getPayState(receipt);
    const approved = findApproved(receipt.payments);
    const mine = receipt.segments.filter((s) => s.my_krw !== null);
    const canPay = state === 'UNPAID' || state === 'RETRY';
    const isPaid = state === 'PAID' && !!approved;
    const canChange = isPaid && canChangeCard(receipt, approved);
    const canCorrect = isPaid && canReport(receipt, approved);
    const ride: Row[] = paid
        ? [
              ['운행 번호', paid.trip_no],
              ['출발', `${paid.origin_name}\n${at(paid.boarded_at)}`],
              [
                  '하차',
                  `${paid.destination_name ?? '-'}\n${at(paid.alighted_at)}`,
              ],
              ['차량 번호', paid.plate_number],
              ['담당 기사', paid.driver_name],
          ]
        : [
              ['출발', at(receipt.started_at)],
              ['도착', at(receipt.ended_at)],
              ['차량 번호', receipt.plate_number],
          ];
    const amount = won(
        state === 'PAID' && approved
            ? approved.amount_krw
            : receipt.payable_krw,
    );
    const failed = receipt.payments.at(-1)?.fail_reason;
    return (
        <Screen
            title={TITLE[state]}
            subtitle={
                canPay ? splitRule(breakdown.mode) : undefined
            }
            onBack={back}
            bar={<MainBar active={canPay ? '택시 호출' : '이용 내역'} />}
            footer={
                canPay ? (
                    <>
                        <Failure>{result.failure || paying.error}</Failure>
                        <Button
                            title={
                                state === 'RETRY'
                                    ? `${won(receipt.payable_krw)} 다시 결제하기`
                                    : `${won(receipt.payable_krw)} 결제하기`
                            }
                            busy={paying.busy}
                            disabled={receipt.payable_krw > 0 && !chosen}
                            onPress={() => handlePay(data)}
                        />
                        <Button
                            kind="plain"
                            title="나중에 결제하기"
                            disabled={paying.busy}
                            onPress={back}
                        />
                    </>
                ) : null
            }
        >
            {/* 확인 중이라는 말은 아래 안내가 한다. 결과가 나온 뒤까지 남지 않게 한다 */}
            {result.isApproved ? (
                <Text role="status" style={styles.done}>
                    {result.message}
                </Text>
            ) : null}
            <Failure>{loading.error}</Failure>
            {state === 'RETRY' && failed && !result.failure ? (
                <Failure>{`지난 결제가 승인되지 않았어요. ${failed}`}</Failure>
            ) : null}
            <View>
                <Amount
                    label={state === 'PAID' ? '실결제액' : '내 결제액'}
                    value={amount.replace(/원$/, '')}
                    unit="원"
                />
                <Text style={styles.sub}>
                    {state === 'PAID' && approved
                        ? `${approved.method_label ?? '결제수단 없음'} · ${at(approved.approved_at)} 승인`
                        : mine.length
                          ? `${mine[0].from_name} → ${mine.at(-1)!.to_name}`
                          : ''}
                </Text>
            </View>
            {state === 'CHECKING' ? (
                <>
                    <Note title="다시 결제하지 마세요">
                        카드사에서 이미 승인됐을 수 있어요. 결과가 나오면 이
                        화면에 보여요.
                    </Note>
                    <Button
                        kind="soft"
                        title="결과 다시 확인"
                        busy={loading.busy}
                        onPress={load}
                    />
                </>
            ) : null}
            {state === 'HELD' ? (
                <Note title="아직 내지 않아도 돼요">
                    신고나 운행 기록을 보고 요금을 확인하고 있어요. 확인이 끝나면 여기에 보여요.
                </Note>
            ) : null}
            {state === 'PAID' ? <Rows items={ride} /> : null}
            <Rows
                items={[
                    ['차량 전체 운임', won(receipt.total_fare_krw), 'car'],
                    ['우리 일행 합계', won(receipt.party_final_krw), 'people'],
                    [
                        '일행 요금 상한',
                        receipt.party_cap_krw === null
                            ? '없음'
                            : won(receipt.party_cap_krw),
                        'shield',
                    ],
                ]}
            />
            <LinkRow
                icon="people"
                title="우리 일행 요금 보기"
                disabled={paying.busy}
                onPress={() =>
                    router.push({
                        pathname: '/me/orders/[orderId]',
                        params: { orderId: receipt.order_id },
                    })
                }
            />
            <Heading
                title="내 분담금"
                right={
                    <InField.Provider value>
                        <Button
                            small
                            kind="plain"
                            title={
                                showsSegments
                                    ? '구간별 계산 접기'
                                    : '구간별 계산 보기'
                            }
                            onPress={() => setShowsSegments(!showsSegments)}
                        />
                    </InField.Provider>
                }
            />
            <Rows
                items={[
                    ...buildShareRows(breakdown).map(
                        ([name, value]): [string, string, IconName?] => [
                            name,
                            value,
                            SHARE_ICON[name],
                        ],
                    ),
                    ['낼 금액', won(breakdown.payable_amount_krw)],
                ]}
            />
            {showsSegments ? (
                <>
                    <Rows items={buildSegmentRows(receipt.segments)} />
                    <Text style={styles.sub}>
                        구간 요금을 그때 탄 사람 수로 나눠요. 딱 나눠지지 않으면
                        먼저 신청한 사람부터 1원씩 더 내요.
                    </Text>
                </>
            ) : null}
            {party.length > 1 ? (
                <>
                    <Heading title="일행 결제" />
                    <Rows
                        items={party.map((one) => [
                            one.display_name,
                            PARTY_STATE[one.payment_state],
                        ])}
                    />
                    <Text style={styles.sub}>
                        다른 일행이 내지 않아도 내 결제에는 영향이 없어요. 이미
                        낸 사람에게는 다시 청구하지 않아요.
                    </Text>
                </>
            ) : null}
            {adjustments.length ? (
                <>
                    <Heading title="돌려받은 내역" />
                    <Rows
                        items={adjustments.map((one) => [
                            `${ADJUSTED[one.kind] ?? '정정'} · ${one.status === 'SUCCEEDED' ? '완료' : one.status === 'FAILED' ? '실패' : '처리 중'}\n${at(one.occurred_at)}`,
                            won(one.amount_krw),
                        ])}
                    />
                </>
            ) : null}
            {receipt.tasks.length || canChange || canCorrect ? (
                <>
                    <Heading title="결제 변경·확인" />
                    {listLatest(receipt.tasks).map((task) => (
                        <LinkRow
                            key={task.task_id}
                            icon="clock"
                            title={`${TASK_NAME[task.kind]} · ${describeState(task)}`}
                            onPress={() =>
                                router.push({
                                    pathname: '/me/payment-tasks/[taskId]',
                                    params: { taskId: task.task_id },
                                })
                            }
                        />
                    ))}
                    {approved && canChange ? (
                        <LinkRow
                            icon="card"
                            title="다른 카드로 바꾸기"
                            onPress={() =>
                                router.push({
                                    pathname: '/me/payments/[paymentId]/card',
                                    params: { paymentId: approved.payment_id },
                                })
                            }
                        />
                    ) : null}
                    {approved && canCorrect ? (
                        <LinkRow
                            icon="warn"
                            title="현장에서도 결제했어요"
                            onPress={() =>
                                router.push({
                                    pathname:
                                        '/me/payments/[paymentId]/correction',
                                    params: { paymentId: approved.payment_id },
                                })
                            }
                        />
                    ) : null}
                </>
            ) : null}
            <LinkRow
                icon="help"
                title="이용 상세·평가·문의"
                disabled={paying.busy}
                onPress={() =>
                    router.push({
                        pathname: '/me/trips/[tripId]/detail',
                        params: { tripId },
                    })
                }
            />
            {canPay && receipt.payable_krw > 0 ? (
                <>
                    <Heading title="결제할 카드" />
                    {cards.map((card) => (
                        <Check
                            key={card.method_id}
                            label={nameCard(card)}
                            checked={chosen === card.method_id}
                            disabled={paying.busy}
                            onChange={() => setChosen(card.method_id)}
                        />
                    ))}
                    <LinkRow
                        icon="card"
                        title={cards.length ? '카드 추가·관리' : '카드 등록하기'
                        }
                        disabled={paying.busy}
                        onPress={() => router.push('/me/pay')}
                    />
                </>
            ) : null}
        </Screen>
    );
}

const styles = StyleSheet.create({
    done: { fontSize: size.item, fontWeight: '700', color: color.ink },
    sub: { fontSize: size.note, lineHeight: 19, color: color.sub },
});
