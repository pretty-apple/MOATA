import {
    Button,
    Check,
    color,
    Failure,
    Field,
    Note,
    Rows,
    Screen,
    useTask,
    Text,
} from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import {
    type Card,
    type CardEdit,
    createCard,
    deleteCard,
    type Fare,
    getMyShare,
    getPaymentSettings,
    listCards,
    listTrips,
    type Settings,
    type Share,
    updateCard,
} from '../../features/pay/api';
import { describeLock, nameCard } from '../../features/pay/cards';
import { readContact } from '../../features/pay/contact';
import { EditCard } from '../../features/pay/EditCard';
import { won } from '../../features/pay/fare';
import { IssueCard } from '../../features/pay/IssueCard';
import { usePayment } from '../../features/pay/usePayment';

export default function Pay() {
    const router = useRouter();
    const [settings, setSettings] = useState<Settings | null>(null);
    const [cards, setCards] = useState<Card[]>([]);
    const [fares, setFares] = useState<Fare[]>([]);
    const [chosen, setChosen] = useState('');
    const [adding, setAdding] = useState<'' | 'contact' | 'card'>('');
    const [editing, setEditing] = useState(''); // 고치고 있는 카드
    const [phone, setPhone] = useState('');
    const [email, setEmail] = useState('');
    const [message, setMessage] = useState('');
    const [failure, setFailure] = useState('');
    const loading = useTask();
    const working = useTask();
    const pay = usePayment();

    const read = async () => {
        const [mine, trips] = await Promise.all([
            listCards(),
            listTrips('ALL', 1),
        ]);
        // 운행이 끝나고 정산되기까지 몇 초 걸린다. 그동안은 주문이 없다
        const settled = trips.items.filter((trip) => trip.share_status);
        const found = await Promise.all(
            // 서버는 끝난 운행의 분담금만 준다. 취소 수수료는 영수증 화면에서 낸다
            settled.map(async (trip): Promise<Fare> =>
                trip.share_status === 'UNPAID' &&
                trip.call_status !== 'CANCELED' &&
                trip.order_id
                    ? { ...trip, share: await getMyShare(trip.order_id) }
                    : trip,
            ),
        );
        setCards(mine);
        setChosen((old) =>
            mine.some((c) => c.method_id === old)
                ? old
                : (mine[0]?.method_id ?? ''),
        );
        setFares(found);
    };
    const load = () =>
        loading.run(async () => {
            await read();
            setSettings(await getPaymentSettings());
        });
    useFocusEffect(useCallback(() => void load(), []));

    const act = (job: () => Promise<string>) =>
        working.run(async () => {
            setMessage('');
            setFailure('');
            try {
                setMessage(await job());
            } finally {
                await read().catch(() => {});
            }
        });
    const handleRegister = (billing_auth_key: string) => {
        setAdding('');
        return act(async () => {
            await createCard({ billing_auth_key });
            return '카드를 등록했어요.';
        });
    };
    const handleEdit = (card: Card, changes: CardEdit) =>
        act(async () => {
            await updateCard(card.method_id, changes);
            setEditing('');
            return '카드 정보를 바꿨어요.';
        });
    const handleRemove = (card: Card) =>
        act(async () => {
            await deleteCard(card.method_id);
            return '카드를 지웠어요.';
        });
    const handlePay = (share: Share) =>
        act(async () => {
            const result = await pay(
                share.share_id,
                chosen,
                share.payable_amount_krw,
            );
            setFailure(result.failure);
            return result.message;
        });

    const contact = readContact(phone, email);
    const busy = working.busy || !!adding;
    return (
        <Screen
            title="요금 결제"
            onBack={() =>
                router.canGoBack() ? router.back() : router.replace('/me')
            }
        >
            {settings?.provider === 'FAKE' ? (
                <Note title="연습용 결제예요">
                    실제 돈은 움직이지 않아요. 카드 종류를 골라 성공과 실패를
                    확인할 수 있어요.
                </Note>
            ) : null}
            {message ? (
                <Text role="status" style={styles.done}>
                    {message}
                </Text>
            ) : null}
            <Failure>{failure || working.error}</Failure>
            {loading.error ? (
                <>
                    <Failure>{loading.error}</Failure>
                    <Button kind="soft" title="다시 불러오기" onPress={load} />
                </>
            ) : null}
            {loading.busy && !settings ? (
                <ActivityIndicator accessibilityLabel="불러오는 중" />
            ) : null}
            {settings ? (
                <>
                    <Text accessibilityRole="header" style={styles.heading}>
                        결제할 카드
                    </Text>
                    {cards.map((card) => (
                        <View key={card.method_id} style={styles.trip}>
                            <View style={styles.card}>
                                <View style={styles.name}>
                                    <Check
                                        label={`${nameCard(card)}${card.is_default ? ' · 기본' : ''}`}
                                        checked={chosen === card.method_id}
                                        disabled={busy}
                                        onChange={() =>
                                            setChosen(card.method_id)
                                        }
                                    />
                                </View>
                                <Button
                                    small
                                    kind="plain"
                                    title="수정"
                                    disabled={busy || card.is_locked}
                                    onPress={() => setEditing(card.method_id)}
                                />
                                <Button
                                    small
                                    kind="plain"
                                    title="삭제"
                                    disabled={
                                        busy ||
                                        card.is_locked ||
                                        cards.length < 2
                                    }
                                    onPress={() => handleRemove(card)}
                                />
                            </View>
                            {card.is_locked ? (
                                <Text style={styles.note}>
                                    {describeLock(card)}
                                </Text>
                            ) : editing === card.method_id ? (
                                <EditCard
                                    card={card}
                                    busy={working.busy}
                                    onSave={(changes) =>
                                        handleEdit(card, changes)
                                    }
                                    onClose={() => setEditing('')}
                                />
                            ) : null}
                        </View>
                    ))}
                    {!cards.length ? (
                        <Text style={styles.empty}>등록한 카드가 없어요.</Text>
                    ) : null}
                    {settings.provider === 'FAKE' ? (
                        Object.entries(settings.fake_cards).map(
                            ([token, name]) => (
                                <Button
                                    key={token}
                                    small
                                    kind="soft"
                                    title={`${name} 등록`}
                                    disabled={busy}
                                    onPress={() => handleRegister(token)}
                                />
                            ),
                        )
                    ) : adding ? (
                        <>
                            {adding === 'contact' ? (
                                <>
                                    <Text style={styles.empty}>
                                        결제사(KG이니시스)가 확인하는 본인
                                        연락처예요. 다음 창에 1,000원이 보여도
                                        카드를 등록할 때는 결제되지 않아요.
                                    </Text>
                                    <Field
                                        label="휴대폰 번호"
                                        value={phone}
                                        onChangeText={setPhone}
                                        keyboardType="phone-pad"
                                        autoComplete="tel"
                                        placeholder="010 1234 5678"
                                    />
                                    <Field
                                        label="이메일"
                                        value={email}
                                        onChangeText={setEmail}
                                        keyboardType="email-address"
                                        autoComplete="email"
                                        placeholder="name@example.com"
                                        hint={
                                            email && !contact
                                                ? '휴대폰 번호와 이메일을 확인해 주세요. 이메일에는 @와 . 말고 다른 기호를 쓸 수 없어요.'
                                                : undefined
                                        }
                                    />
                                    <Button
                                        title="다음"
                                        disabled={!contact}
                                        onPress={() => setAdding('card')}
                                    />
                                </>
                            ) : (
                                <IssueCard
                                    settings={settings}
                                    contact={
                                        settings.needs_contact && contact
                                            ? contact
                                            : undefined
                                    }
                                    onDone={handleRegister}
                                    onFail={(reason) => {
                                        setAdding('');
                                        setMessage('');
                                        setFailure(reason);
                                    }}
                                />
                            )}
                            <Button
                                kind="plain"
                                title="등록 그만두기"
                                onPress={() => setAdding('')}
                            />
                        </>
                    ) : (
                        <Button
                            kind="soft"
                            title="카드 등록하기"
                            disabled={busy}
                            onPress={() =>
                                setAdding(
                                    settings.needs_contact ? 'contact' : 'card',
                                )
                            }
                        />
                    )}
                    <Text accessibilityRole="header" style={styles.heading}>
                        내 요금
                    </Text>
                    {fares.map(
                        ({
                            call_id,
                            call_status,
                            trip_id,
                            started_at,
                            destination_name,
                            my_paid_amount_krw,
                            share_status,
                            share,
                        }) => (
                            <View key={call_id} style={styles.trip}>
                                <Rows
                                    items={[
                                        [
                                            `${started_at ? new Date(started_at).toLocaleDateString('ko-KR') : ''} ${destination_name ?? ''}${call_status === 'CANCELED' ? ' 취소 수수료' : ''}`,
                                            share
                                                ? `${won(share.payable_amount_krw)}${share.is_billing_held ? ' (청구 보류)' : ''}`
                                                : share_status === 'PAID'
                                                  ? `${won(my_paid_amount_krw)} 결제 완료`
                                                  : share_status === 'UNPAID'
                                                    ? '내지 않음'
                                                    : '청구 취소',
                                        ],
                                    ]}
                                />
                                {trip_id && share_status ? (
                                    <Button
                                        small
                                        kind="soft"
                                        title={
                                            share_status === 'UNPAID' && !share
                                                ? '취소 수수료 내기'
                                                : '요금 자세히 보기'
                                        }
                                        onPress={() =>
                                            router.push({
                                                pathname: '/me/trips/[tripId]',
                                                params: { tripId: trip_id },
                                            })
                                        }
                                    />
                                ) : null}
                                {share?.booking_fee_krw ? (
                                    <Text style={styles.note}>
                                        {`${share.mode === 'EXTERNAL_POOL' ? '동승 호출료' : '예약료'} ${won(share.booking_fee_krw)} 포함`}
                                    </Text>
                                ) : null}
                                {!share ? null : share.is_billing_held ? (
                                    <Text style={styles.empty}>
                                        요금을 확인하고 있어요. 확인이 끝날
                                        때까지 내지 않아도 돼요.
                                    </Text>
                                ) : (
                                    <Button
                                        title={`${won(share.payable_amount_krw)} 결제하기`}
                                        busy={working.busy}
                                        disabled={!chosen || !!adding}
                                        onPress={() => handlePay(share)}
                                    />
                                )}
                            </View>
                        ),
                    )}
                    {!fares.length ? (
                        <Text style={styles.empty}>낼 요금이 없어요.</Text>
                    ) : null}
                </>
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
    card: {
        flexDirection: 'row',
        justifyContent: 'space-between',
        alignItems: 'center',
    },
    name: { flex: 1 },
    trip: { gap: 8 },
    done: { fontSize: 15, fontWeight: '700', color: color.ink },
    empty: { fontSize: 15, color: color.ink },
    note: { fontSize: 13, color: color.sub },
});
