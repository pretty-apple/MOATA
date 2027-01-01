import {
    ApiError,
    Button,
    Check,
    Failure,
    Note,
    Rows,
    useIdempotencyKey,
    useTask,
} from '@moata/shared';
import { useState } from 'react';

import { won } from '../pay/fare';
import { limitRows } from '../pickup/actions';
import { cancelReservation, type ReservationDetail } from './api';
import { REASONS } from './reservation';

type Props = {
    reservation: ReservationDetail;
    onRefuse: () => Promise<unknown>;
    onDone: (restrictedUntil: string | null) => void;
    onClose: () => void;
};

/** 보고 있던 수수료와 다르면 서버가 취소하지 않는다. 그때는 예약을 다시 불러와 새 수수료를 보여 준다. */
export function CancelReservation({
    reservation,
    onRefuse,
    onDone,
    onClose,
}: Props) {
    const [reason, setReason] = useState('');
    const { busy, error, run } = useTask();
    const keyOf = useIdempotencyKey();
    const fee = reservation.cancel_fee_krw ?? 0;

    const handleCancel = () =>
        run(async () => {
            const body = { reason, confirmed_fee_krw: fee };
            try {
                const { restricted_until } = await cancelReservation(
                    reservation.reservation_id,
                    body,
                    keyOf(body),
                );
                onDone(restricted_until);
            } catch (e) {
                if (e instanceof ApiError && e.status === 409)
                    await onRefuse().catch(() => {});
                throw e;
            }
        });

    return (
        <>
            <Note
                title={
                    fee
                        ? `취소 수수료 ${won(fee)}을 받아요`
                        : '지금은 무료로 취소할 수 있어요'
                }
            >
                {fee
                    ? '이미 기사가 정해졌기 때문이에요. 취소한 뒤 내 정보의 요금 결제에서 내면 돼요.'
                    : undefined}
            </Note>
            <Rows items={limitRows(reservation)} />
            {REASONS.map(([code, name]) => (
                <Check
                    key={code}
                    label={name}
                    checked={reason === code}
                    disabled={busy}
                    onChange={() => setReason(code)}
                />
            ))}
            <Failure>{error}</Failure>
            <Button
                title={fee ? `${won(fee)} 내고 예약 취소하기` : '예약 취소하기'}
                busy={busy}
                disabled={!reason}
                onPress={handleCancel}
            />
            <Button
                kind="plain"
                title="취소하지 않기"
                disabled={busy}
                onPress={onClose}
            />
        </>
    );
}
