import {
    Button,
    Failure,
    Note,
    Rows,
    Screen,
    useIdempotencyKey,
    useTask,
    color,
} from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useRef, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { api } from '../../../features/auth/api';
import { won } from '../../../features/pay/fare';
import {
    getReservation,
    type ReservationDetail,
} from '../../../features/reservation/api';
import { CardChoice, useCards } from '../../../features/reservation/CardChoice';
import { FareNote } from '../../../features/reservation/FareNote';
import {
    buildCallNow,
    canCallNow,
    followUpHref,
} from '../../../features/reservation/follow-up';
import { TAXI } from '../../../features/reservation/reservation';
import { useFares } from '../../../features/reservation/useFares';
import { createCall } from '../../../features/ride-request/api';
import { createResend, recoveryOf } from '../../../features/ride-request/call';

export default function CallNowScreen() {
    const { reservationId } = useLocalSearchParams<{ reservationId: string }>();
    return <CallNow key={reservationId} id={reservationId} />;
}

/** 기사를 찾지 못한 예약과 같은 길로 택시를 바로 부른다. 누르기 전에는 접수하지 않는다. */
function CallNow({ id }: { id: string }) {
    const router = useRouter();
    const [old, setOld] = useState<ReservationDetail | null>(null);
    const loading = useTask();
    const sending = useTask();
    const choice = useCards();
    const [isRestricted, setRestricted] = useState(false);
    const keyOf = useIdempotencyKey();
    const [send] = useState(() =>
        createResend(
            (body: ReturnType<typeof buildCallNow>) =>
                createCall(body, keyOf(body)),
            // 휴대폰 시계가 틀려도 서버가 받는 준비 시각이 되게 한다
            () => api.clock.past() ?? Date.now(),
        ),
    );
    const load = () =>
        loading.run(async () => setOld(await getReservation(id)));
    const isHere = useRef(false);
    useFocusEffect(
        useCallback(() => {
            isHere.current = true;
            void load();
            return () => {
                isHere.current = false;
            };
        }, []),
    );
    const isReady = !!old && canCallNow(old);
    const estimate = useFares(
        isReady
            ? { origin: old.origin, destination: old.destination, via: old.via }
            : null,
    );

    const handleSend = () =>
        sending.run(async () => {
            if (!old) return;
            setRestricted(false);
            const found = await send((readyAt) =>
                buildCallNow(old, choice.cardId, readyAt),
            ).catch((e) => {
                setRestricted(recoveryOf(e) === 'RESTRICTED');
                throw e;
            });
            // 기다리다 다른 화면으로 갔으면 그 화면을 바꾸지 않는다
            if (isHere.current) router.replace(followUpHref(found, null));
        });

    const fare = old && estimate.fares?.[old.taxi_type];
    return (
        <Screen
            title="지금 바로 부르기"
            subtitle={old ? `${old.origin.name}에서 ${old.destination.name}까지` : undefined}
            onBack={() =>
                router.canGoBack()
                    ? router.back()
                    : router.replace('/me/reservations')
            }
            footer={
                isReady ? (
                    <>
                        <Failure>{sending.error}</Failure>
                        {isRestricted ? (
                            <Button
                                kind="soft"
                                title="내 이용 제한 확인하기"
                                onPress={() => router.push('/me/restrictions')}
                            />
                        ) : null}
                        <Button
                            title="택시 부르기"
                            busy={sending.busy}
                            disabled={!choice.cardId}
                            onPress={handleSend}
                        />
                    </>
                ) : undefined
            }
        >
            {loading.error ? (
                <>
                    <Failure>{loading.error}</Failure>
                    <Button kind="soft" title="다시 불러오기" onPress={load} />
                </>
            ) : null}
            {!old && loading.busy ? (
                <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
            ) : null}
            {old && !isReady ? (
                <Note title="지금은 이 예약에서 바로 부를 수 없어요">
                    기사를 찾지 못해 끝난 예약에서만 이어서 부를 수 있어요.
                </Note>
            ) : null}
            {isReady ? (
                <>
                    <Rows
                        items={[
                            ['출발지', old.origin.name],
                            ...(old.via
                                ? [['경유지', old.via.name] as [string, string]]
                                : []),
                            ['목적지', old.destination.name],
                            [
                                '차종',
                                TAXI.find(([code]) => code === old.taxi_type)?.[1] ?? '-',
                            ],
                            ['인원', `${old.headcount}명`],
                            ...(fare != null
                                ? [['예상 요금', won(fare)] as [string, string]]
                                : []),
                        ]}
                    />
                    <FareNote estimate={estimate} taxiType={old.taxi_type} />
                    <CardChoice choice={choice} busy={sending.busy} />
                    <Note title="예약료는 없어요">
                        끝난 예약에는 요금을 받지 않아요. 이 호출의 요금만 내면 돼요.
                    </Note>
                </>
            ) : null}
        </Screen>
    );
}
