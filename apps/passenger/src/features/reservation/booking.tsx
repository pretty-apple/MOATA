import { Button, color, Field, Heading, Note, Rows, Text, useIdempotencyKey } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useRef, useState } from 'react';
import { StyleSheet, View } from 'react-native';

import { api } from '../auth/api';
import { won } from '../pay/fare';
import type { useApply } from '../ride-request/apply';
import type { readRideStart, RideRoute } from '../ride-request/handoff';
import { createReservation, type TaxiType } from './api';
import { CardChoice, type useCards } from './CardChoice';
import { FareNote } from './FareNote';
import { followUpHref } from './follow-up';
import { PlaceField } from './PlaceField';
import { fillAddress, readTime, suggestTime, TAXI } from './reservation';
import { useFares } from './useFares';

type Given = {
    first: ReturnType<typeof readRideStart>;
    route: RideRoute | null;
    headcount: number;
    choice: ReturnType<typeof useCards>;
    applying: ReturnType<typeof useApply>;
};

export function useBooking({ first, route, headcount, choice, applying }: Given) {
    const router = useRouter();
    const [time, setTime] = useState(() =>
        suggestTime(api.clock.now() ?? Date.now()),
    );
    const [via, setVia] = useState(first.via);
    const [taxiType, setTaxiType] = useState<TaxiType>(first.taxiType);
    const keyOf = useIdempotencyKey();
    const isHere = useRef(false);
    useFocusEffect(
        useCallback(() => {
            isHere.current = true;
            return () => {
                isHere.current = false;
            };
        }, []),
    );

    const { scheduledAt, hint } = readTime(time, api.clock.now() ?? Date.now());
    const estimate = useFares(
        route && scheduledAt
            ? { ...route, via, scheduled_at: scheduledAt }
            : null,
    );
    const fare = estimate.fares?.[taxiType];
    const isReady = !!scheduledAt && fare != null && !!choice.cardId;

    const apply = () =>
        applying.run(async () => {
            if (!route || !scheduledAt) return;
            const body = {
                origin: fillAddress(route.origin),
                destination: fillAddress(route.destination),
                via: via && fillAddress(via),
                scheduled_at: scheduledAt,
                taxi_type: taxiType,
                headcount,
                method_id: choice.cardId,
                ...(first.parentCallId
                    ? { parent_call_id: first.parentCallId }
                    : null),
            };
            const found = await createReservation(body, keyOf(body));
            // 기다리다 다른 화면으로 갔으면 그 화면을 바꾸지 않는다
            if (!isHere.current) return;
            router.replace(followUpHref(found, scheduledAt));
        });
    return {
        time, setTime, hint, scheduledAt, via, setVia, taxiType, setTaxiType, estimate, fare, isReady, apply,
    };
}

type Props = {
    booking: ReturnType<typeof useBooking>;
    choice: Given['choice'];
    busy: boolean;
};

export function BookingTime({ booking, busy }: Omit<Props, 'choice'>) {
    const { taxiType, estimate, fare } = booking;
    return (
        <>
            <Field
                label="오늘 탈 시각"
                value={booking.time}
                onChangeText={booking.setTime}
                keyboardType="numbers-and-punctuation"
                placeholder="18:30"
                maxLength={5}
                editable={!busy}
                hint={booking.hint || undefined}
            />
            {booking.scheduledAt ? (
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
        </>
    );
}

export function BookingPane({ booking, choice, busy }: Props) {
    const { via, taxiType } = booking;
    return (
        <>
            <Heading title="차종" />
            <View style={styles.choices}>
                {TAXI.map(([code, name]) => (
                    <Button
                        key={code}
                        small
                        kind={taxiType === code ? 'primary' : 'soft'}
                        title={name}
                        disabled={busy || (!!via && code !== 'MEDIUM')}
                        onPress={() => booking.setTaxiType(code)}
                    />
                ))}
            </View>
            {taxiType === 'MEDIUM' ? (
                <PlaceField
                    label="경유지"
                    place={via}
                    busy={busy}
                    onChange={booking.setVia}
                    isOptional
                />
            ) : (
                <Text style={styles.sub}>모범택시는 경유지를 넣을 수 없어요.</Text>
            )}
            <CardChoice choice={choice} busy={busy} />
            <Note title="기사가 정해진 뒤 취소하면 2,000원을 받아요">
                그 전에는 무료로 취소할 수 있어요. 기사를 찾지 못하면 요금을 받지 않아요.
            </Note>
        </>
    );
}

const styles = StyleSheet.create({
    choices: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
    sub: { fontSize: 13, color: color.sub },
});
