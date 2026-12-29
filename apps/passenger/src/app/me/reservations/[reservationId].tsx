import { Button, Failure, Note, Rows, Screen, useTask } from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { won } from '../../../features/pay/fare';
import {
    getReservation,
    type ReservationDetail,
} from '../../../features/reservation/api';
import { CancelReservation } from '../../../features/reservation/CancelReservation';
import { EditReservation } from '../../../features/reservation/EditReservation';
import {
    canCancel,
    canChange,
    clockOf,
    describeFailure,
    STATUS,
    TAXI,
} from '../../../features/reservation/reservation';
import { reservationHref } from '../../../features/ride-request/handoff';

export default function ReservationScreen() {
    const { reservationId } = useLocalSearchParams<{ reservationId: string }>();
    return <ReservationView key={reservationId} id={reservationId} />;
}

function buildRows(r: ReservationDetail): [string, string][] {
    const rows: [string, string][] = [
        ['상태', STATUS[r.status]],
        [
            '탈 시각',
            new Date(r.scheduled_at).toLocaleString('ko-KR', {
                dateStyle: 'medium',
                timeStyle: 'short',
            }),
        ],
    ];
    // 걸어갈 승차장이 없으면 탈 시각과 같다
    if (canCancel(r) && clockOf(r.leave_at) !== clockOf(r.scheduled_at))
        rows.push(['나설 시각', clockOf(r.leave_at)]);
    rows.push(['출발지', r.origin.name]);
    if (r.via) rows.push(['경유지', r.via.name]);
    rows.push(
        ['목적지', r.destination.name],
        ['차종', TAXI.find(([code]) => code === r.taxi_type)?.[1] ?? '-'],
        ['인원', `${r.headcount}명`],
        ['예상 요금', won(r.fare_estimate_krw)],
        ['예약료', won(r.booking_fee_krw)],
    );
    return rows;
}

/** 예약 하나. 기사를 찾기 전에는 바꿀 수 있고, 출발하기 전에는 취소할 수 있다. */
function ReservationView({ id }: { id: string }) {
    const router = useRouter();
    const [found, setFound] = useState<ReservationDetail | null>(null);
    const [open, setOpen] = useState<'EDIT' | 'CANCEL' | null>(null);
    const { busy, error, run } = useTask();
    const refresh = async () => setFound(await getReservation(id));
    const load = () => run(refresh);
    useFocusEffect(useCallback(() => void load(), []));

    const close = () => setOpen(null);
    const hasRide =
        found?.status === 'CONFIRMED' || found?.status === 'BOARDED';
    const isOver = found?.status === 'UNMATCHED' || found?.status === 'CANCELED';
    return (
        <Screen
            title="예약 내용"
            onBack={() =>
                router.canGoBack()
                    ? router.back()
                    : router.replace('/me/reservations')
            }
        >
            {error ? (
                <>
                    <Failure>{error}</Failure>
                    <Button kind="soft" title="다시 불러오기" onPress={load} />
                </>
            ) : null}
            {!found && busy ? (
                <ActivityIndicator accessibilityLabel="불러오는 중" />
            ) : null}
            {found ? (
                <>
                    {found.status === 'UNMATCHED' ? (
                        <Note title="기사를 찾지 못했어요">
                            {describeFailure(found.fail_reason)}
                        </Note>
                    ) : null}
                    <Rows items={buildRows(found)} />
                    {open === 'EDIT' && canChange(found) ? (
                        <EditReservation
                            reservation={found}
                            onDone={async () => {
                                await refresh();
                                close();
                            }}
                            onClose={close}
                        />
                    ) : null}
                    {open === 'CANCEL' && canCancel(found) ? (
                        <CancelReservation
                            reservation={found}
                            onChange={refresh}
                            onClose={close}
                        />
                    ) : null}
                    {!open && hasRide ? (
                        <Button
                            title="기사와 차량 보기"
                            onPress={() =>
                                router.push({
                                    pathname: '/calls/[callId]',
                                    params: { callId: found.call_id },
                                })
                            }
                        />
                    ) : null}
                    {!open && canChange(found) ? (
                        <Button
                            kind="soft"
                            title="시각이나 장소 바꾸기"
                            onPress={() => setOpen('EDIT')}
                        />
                    ) : null}
                    {!open && canCancel(found) ? (
                        <Button
                            kind="plain"
                            title="예약 취소"
                            onPress={() => setOpen('CANCEL')}
                        />
                    ) : null}
                    {isOver ? (
                        <Button
                            kind="soft"
                            title="같은 길로 다시 예약하기"
                            onPress={() =>
                                router.push(
                                    reservationHref(found, found.call_id),
                                )
                            }
                        />
                    ) : null}
                </>
            ) : null}
        </Screen>
    );
}
