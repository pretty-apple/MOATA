import { Button, Failure, Note, Rows, Screen, useTask, color } from '@moata/shared';
import {
    useFocusEffect,
    useLocalSearchParams,
    useNavigationContainerRef,
    useRouter,
} from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { api } from '../../../features/auth/api';
import { won } from '../../../features/pay/fare';
import { isRestricted, isShowing } from '../../../features/pickup/actions';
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
    nameTime,
    STATUS,
    TAXI,
} from '../../../features/reservation/reservation';
import { canCallNow } from '../../../features/reservation/follow-up';
import { rebookHref } from '../../../features/ride-request/handoff';

export default function ReservationScreen() {
    const { reservationId, isEarlier } = useLocalSearchParams<{
        reservationId: string;
        isEarlier?: string;
    }>();
    return (
        <ReservationView
            key={reservationId}
            id={reservationId}
            isEarlier={!!isEarlier}
        />
    );
}

function buildRows(r: ReservationDetail): [string, string][] {
    const rows: [string, string][] = [
        ['상태', STATUS[r.status]],
        ['탈 시각', nameTime(r.scheduled_at)],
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

/**
 * 예약 하나. 기사를 찾기 전에는 바꿀 수 있고, 출발하기 전에는 취소할 수 있다.
 * isEarlier는 이어서 신청했지만 이 예약이 먼저 접수돼 있던 때다.
 */
function ReservationView({ id, isEarlier }: { id: string; isEarlier: boolean }) {
    const router = useRouter();
    const root = useNavigationContainerRef();
    const [found, setFound] = useState<ReservationDetail | null>(null);
    const [open, setOpen] = useState<'EDIT' | 'CANCEL' | null>(null);
    const { busy, error, run } = useTask();
    const refresh = async () => {
        const next = await getReservation(id);
        setFound(next);
        // 그사이 기사가 정해지거나 출발했으면 더는 할 수 없는 일을 닫는다
        setOpen((old) =>
            (old === 'EDIT' && !canChange(next)) ||
            (old === 'CANCEL' && !canCancel(next))
                ? null
                : old,
        );
        return next;
    };
    const load = () => run(async () => void (await refresh()));
    /** 화면을 켜 둔 사이 바뀌었을 수 있는 수수료와 취소 횟수를 새로 읽고 연다. */
    const openCancel = () =>
        run(async () => {
            if (canCancel(await refresh())) setOpen('CANCEL');
        });
    useFocusEffect(useCallback(() => void load(), []));

    const close = () => setOpen(null);
    /** 저장된 것을 먼저 보여 준다. 다시 불러오지 못해도 옛 예약이 남지 않는다. */
    const finish = (next: ReservationDetail) => {
        setFound(next);
        close();
        void load();
    };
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
                <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
            ) : null}
            {found ? (
                <>
                    {isEarlier ? (
                        <Note title="먼저 접수된 예약이 있어요">
                            한 예약에서는 한 번만 이어서 신청할 수 있어 그 예약을 보여
                            드려요.
                        </Note>
                    ) : null}
                    {found.status === 'UNMATCHED' ? (
                        <Note title="기사를 찾지 못했어요">
                            {describeFailure(found.fail_reason)}
                        </Note>
                    ) : null}
                    <Rows items={buildRows(found)} />
                    {open === 'EDIT' ? (
                        <EditReservation
                            reservation={found}
                            onDone={(changed) =>
                                // 나설 시각은 다시 불러와야 안다. 그때까지 숨긴다
                                finish({
                                    ...found,
                                    ...changed,
                                    leave_at: changed.scheduled_at,
                                })
                            }
                            onClose={close}
                        />
                    ) : null}
                    {open === 'CANCEL' ? (
                        <CancelReservation
                            reservation={found}
                            onRefuse={refresh}
                            onDone={(restrictedUntil) => {
                                finish({ ...found, status: 'CANCELED' });
                                // 기다리다 다른 화면으로 갔으면 그 화면을 바꾸지 않는다
                                if (
                                    isShowing(
                                        root.getCurrentRoute(),
                                        ['me/reservations/[reservationId]'],
                                        id,
                                    ) &&
                                    isRestricted(
                                        restrictedUntil,
                                        api.clock.past(),
                                    )
                                )
                                    router.push('/me/restrictions');
                            }}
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
                            disabled={busy}
                            onPress={() => setOpen('EDIT')}
                        />
                    ) : null}
                    {!open && canCancel(found) ? (
                        <Button
                            kind="plain"
                            title="예약 취소"
                            busy={busy}
                            onPress={openCancel}
                        />
                    ) : null}
                    {canCallNow(found) ? (
                        <Button
                            title="지금 바로 부르기"
                            onPress={() =>
                                router.push({
                                    pathname: '/me/reservations/call-now',
                                    params: { reservationId: id },
                                })
                            }
                        />
                    ) : null}
                    {isOver ? (
                        <Button
                            kind="soft"
                            title="같은 길로 다시 예약하기"
                            onPress={() => router.push(rebookHref(found))}
                        />
                    ) : null}
                </>
            ) : null}
        </Screen>
    );
}
