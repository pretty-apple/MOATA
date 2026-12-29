import {
    Button,
    Check,
    color,
    Failure,
    Field,
    Note,
    Rows,
    Screen,
    useIdempotencyKey,
    useTask,
} from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useRef, useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { api } from '../../../features/auth/api';
import { type Card, listCards } from '../../../features/pay/api';
import { nameCard } from '../../../features/pay/cards';
import { won } from '../../../features/pay/fare';
import {
    createReservation,
    type TaxiType,
} from '../../../features/reservation/api';
import { FareNote } from '../../../features/reservation/FareNote';
import { PlaceField } from '../../../features/reservation/PlaceField';
import {
    fillAddress,
    readTime,
    suggestTime,
    TAXI,
} from '../../../features/reservation/reservation';
import { useFares } from '../../../features/reservation/useFares';
import {
    readReservation,
    readRideRoute,
    type RideRoute,
} from '../../../features/ride-request/handoff';
import { RestartRide } from '../../../features/ride-request/restart';

export default function NewReservationScreen() {
    const params = useLocalSearchParams();
    const route = readRideRoute(params);
    const first = readReservation(params);
    return route ? (
        <NewReservation
            key={JSON.stringify([route, first])}
            route={route}
            first={first}
        />
    ) : (
        <RestartRide />
    );
}

type Props = {
    route: RideRoute;
    first: ReturnType<typeof readReservation>;
};

/** 오늘 탈 시각을 정해 택시를 혼자(우리 일행끼리) 예약한다. */
function NewReservation({ route, first }: Props) {
    const router = useRouter();
    const [time, setTime] = useState(() => suggestTime(api.clock.now() ?? Date.now()));
    const [via, setVia] = useState(first.via);
    const [taxiType, setTaxiType] = useState<TaxiType>(first.taxiType);
    const [headcount, setHeadcount] = useState(first.headcount);
    const [cards, setCards] = useState<Card[] | null>(null);
    const [cardId, setCardId] = useState('');
    const loading = useTask();
    const sending = useTask();
    const keyOf = useIdempotencyKey();

    const loadCards = () =>
        loading.run(async () => {
            const found = await listCards();
            const main = found.find((card) => card.is_default) ?? found[0];
            setCards(found);
            setCardId((old) =>
                found.some((card) => card.method_id === old)
                    ? old
                    : (main?.method_id ?? ''),
            );
        });
    const isHere = useRef(false);
    useFocusEffect(
        useCallback(() => {
            isHere.current = true;
            void loadCards();
            return () => {
                isHere.current = false;
            };
        }, []),
    );

    const { scheduledAt, hint } = readTime(time, api.clock.now() ?? Date.now());
    const estimate = useFares(
        scheduledAt ? { ...route, via, scheduled_at: scheduledAt } : null,
    );
    const fare = estimate.fares?.[taxiType];
    const isReady = !!scheduledAt && fare != null && !!cardId;

    const handleSend = () =>
        sending.run(async () => {
            if (!scheduledAt) return;
            const body = {
                origin: fillAddress(route.origin),
                destination: fillAddress(route.destination),
                via: via && fillAddress(via),
                scheduled_at: scheduledAt,
                taxi_type: taxiType,
                headcount,
                method_id: cardId,
                ...(first.parentCallId
                    ? { parent_call_id: first.parentCallId }
                    : null),
            };
            const { reservation_id } = await createReservation(
                body,
                keyOf(body),
            );
            // 기다리다 다른 화면으로 갔으면 그 화면을 바꾸지 않는다
            if (!isHere.current) return;
            router.replace({
                pathname: '/me/reservations/[reservationId]',
                params: { reservationId: reservation_id },
            });
        });
    const heading = (text: string) => (
        <Text accessibilityRole="header" style={styles.heading}>
            {text}
        </Text>
    );

    return (
        <Screen
            title="시간 예약"
            subtitle={`${route.origin.name}에서 ${route.destination.name}까지`}
            onBack={() =>
                router.canGoBack()
                    ? router.back()
                    : router.replace('/me/reservations')
            }
            footer={
                <>
                    <Failure>{sending.error}</Failure>
                    <Button
                        title="예약하기"
                        busy={sending.busy}
                        disabled={!isReady}
                        onPress={handleSend}
                    />
                </>
            }
        >
            <Field
                label="오늘 탈 시각"
                value={time}
                onChangeText={setTime}
                keyboardType="numbers-and-punctuation"
                placeholder="18:30"
                maxLength={5}
                editable={!sending.busy}
                hint={hint || undefined}
            />
            {heading('차종')}
            <View style={styles.choices}>
                {TAXI.map(([code, name]) => (
                    <Button
                        key={code}
                        small
                        kind={taxiType === code ? 'primary' : 'soft'}
                        title={name}
                        disabled={sending.busy || (!!via && code !== 'MEDIUM')}
                        onPress={() => setTaxiType(code)}
                    />
                ))}
            </View>
            {taxiType === 'MEDIUM' ? (
                <PlaceField
                    label="경유지"
                    place={via}
                    busy={sending.busy}
                    onChange={setVia}
                    isOptional
                />
            ) : (
                <Text style={styles.sub}>
                    모범택시는 경유지를 넣을 수 없어요.
                </Text>
            )}
            {heading('함께 타는 사람 (나 포함)')}
            <View style={styles.choices}>
                {[1, 2, 3, 4].map((count) => (
                    <Button
                        key={count}
                        small
                        kind={headcount === count ? 'primary' : 'soft'}
                        title={`${count}명`}
                        disabled={sending.busy}
                        onPress={() => setHeadcount(count)}
                    />
                ))}
            </View>
            {heading('예상 요금')}
            {scheduledAt ? (
                <FareNote estimate={estimate} taxiType={taxiType} />
            ) : (
                <Text style={styles.sub}>탈 시각을 정하면 보여요.</Text>
            )}
            {fare != null ? (
                <Rows
                    items={[
                        ['예상 요금', won(fare)],
                        ['예약료', '2,000원 (탄 뒤 요금에 더해요)'],
                    ]}
                />
            ) : null}
            {heading('결제할 카드')}
            {cards?.map((card) => (
                <Check
                    key={card.method_id}
                    label={nameCard(card)}
                    checked={cardId === card.method_id}
                    disabled={sending.busy}
                    onChange={() => setCardId(card.method_id)}
                />
            ))}
            {loading.error ? (
                <>
                    <Failure>{loading.error}</Failure>
                    <Button
                        kind="soft"
                        title="카드 다시 불러오기"
                        onPress={loadCards}
                    />
                </>
            ) : null}
            {cards ? (
                <Button
                    kind="soft"
                    title={cards.length ? '카드 추가·관리' : '카드 등록하기'}
                    disabled={sending.busy}
                    onPress={() => router.push('/me/pay')}
                />
            ) : null}
            <Note title="기사가 정해진 뒤 취소하면 2,000원을 받아요">
                그 전에는 무료로 취소할 수 있어요. 기사를 찾지 못하면 요금을 받지 않아요.
            </Note>
        </Screen>
    );
}

const styles = StyleSheet.create({
    heading: { fontSize: 17, fontWeight: '700', color: color.ink },
    choices: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
    sub: { fontSize: 13, color: color.sub },
});
