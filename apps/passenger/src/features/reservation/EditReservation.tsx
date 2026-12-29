import { ApiError, Button, Failure, Field, Rows, useTask } from '@moata/shared';
import { useState } from 'react';

import { api } from '../auth/api';
import { won } from '../pay/fare';
import { type Reservation, updateReservation } from './api';
import { FareNote } from './FareNote';
import { PlaceField } from './PlaceField';
import { buildChanges, clockOf, readTime } from './reservation';
import { useFares } from './useFares';

type Props = {
    reservation: Reservation;
    onDone: () => Promise<void>;
    onClose: () => void;
};

/** 시각과 장소를 바꾼다. 새 예상 요금을 보고 확인해야 저장된다. */
export function EditReservation({ reservation, onDone, onClose }: Props) {
    const { reservation_id, via, taxi_type } = reservation;
    const [time, setTime] = useState(clockOf(reservation.scheduled_at));
    const [origin, setOrigin] = useState(reservation.origin);
    const [destination, setDestination] = useState(reservation.destination);
    const { busy, error, run } = useTask();

    const { scheduledAt, hint } = readTime(time, api.clock.now() ?? Date.now());
    const route = { origin, destination };
    const changes = scheduledAt
        ? buildChanges(reservation, route, scheduledAt)
        : null;
    const estimate = useFares(
        changes && scheduledAt
            ? { ...route, via, scheduled_at: scheduledAt }
            : null,
    );
    const fare = estimate.fares?.[taxi_type];

    const handleSave = () =>
        run(async () => {
            if (!changes || fare == null) return;
            try {
                await updateReservation(reservation_id, changes, fare);
            } catch (e) {
                if (e instanceof ApiError && e.code === 'FARE_ESTIMATE_CHANGED')
                    estimate.reload();
                throw e;
            }
            await onDone();
        });

    return (
        <>
            <Field
                label="오늘 탈 시각"
                value={time}
                onChangeText={setTime}
                keyboardType="numbers-and-punctuation"
                placeholder="18:30"
                maxLength={5}
                editable={!busy}
                hint={hint || undefined}
            />
            <PlaceField
                label="출발지"
                place={origin}
                busy={busy}
                onChange={(place) => place && setOrigin(place)}
            />
            <PlaceField
                label="목적지"
                place={destination}
                busy={busy}
                onChange={(place) => place && setDestination(place)}
            />
            {changes ? (
                <FareNote estimate={estimate} taxiType={taxi_type} />
            ) : null}
            {changes && fare != null ? (
                <Rows
                    items={[
                        ['지금 예상 요금', won(reservation.fare_estimate_krw)],
                        ['바꾼 뒤 예상 요금', won(fare)],
                    ]}
                />
            ) : null}
            <Failure>{error}</Failure>
            <Button
                title="이대로 바꾸기"
                busy={busy}
                disabled={!changes || fare == null}
                onPress={handleSave}
            />
            <Button
                kind="plain"
                title="바꾸지 않기"
                disabled={busy}
                onPress={onClose}
            />
        </>
    );
}
