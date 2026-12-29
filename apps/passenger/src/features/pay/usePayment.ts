import { ApiError } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { useRef } from 'react';

import { createPayment } from './api';
import { won } from './fare';

/** 결제하고 화면에 보일 말을 돌려준다. */
export function usePayment() {
    // 응답을 못 받은 결제. 다시 누르면 같은 키로 보내 두 번 결제되지 않는다
    const asked = useRef<{ what: string; key: string } | null>(null);

    return async (
        shareId: string,
        methodId: string | null,
        amount: number,
    ): Promise<{ message: string; failure: string; isApproved: boolean }> => {
        const what = `${shareId} ${methodId}`;
        if (asked.current?.what !== what)
            asked.current = { what, key: randomUUID() };
        try {
            const paid = await createPayment(
                shareId,
                { method_id: methodId, confirmed_amount_krw: amount },
                asked.current.key,
            );
            asked.current = null;
            if (paid.status === 'APPROVED')
                return {
                    message: `${won(paid.amount_krw)}을 결제했어요.`,
                    failure: '',
                    isApproved: true,
                };
            if (paid.status !== 'FAILED')
                return {
                    message:
                        '카드사에 결제 결과를 확인하고 있어요. 다시 결제하지 말고 잠시 후 확인해 주세요.',
                    failure: '',
                    isApproved: false,
                };
            return {
                message: '',
                failure: `결제하지 못했어요. ${paid.fail_reason ?? ''}`.trim(),
                isApproved: false,
            };
        } catch (e) {
            if (e instanceof ApiError && e.status >= 400 && e.status < 500)
                asked.current = null;
            throw e;
        }
    };
}
