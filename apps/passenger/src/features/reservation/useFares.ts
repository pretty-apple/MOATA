import { useEffect, useState } from 'react';

import { messageOf } from '../ride-request/api';
import { type FareQuery, type Fares, getFares } from './api';

type Result = { key: string; fares: Fares | null; error: string };

/** 조건이 바뀔 때마다 예상 요금을 다시 받는다. 앞 조건의 답이 늦게 와도 쓰지 않는다. */
export function useFares(query: FareQuery | null) {
    const [result, setResult] = useState<Result | null>(null);
    const [tries, setTries] = useState(0);
    const key = JSON.stringify(query);
    useEffect(() => {
        // 앞 조건으로 돌아와도 새로 받을 때까지 옛 요금을 쓰지 않는다
        setResult(null);
        if (!query) return;
        let isCurrent = true;
        const show = (fares: Fares | null, error: string) => {
            if (isCurrent) setResult({ key, fares, error });
        };
        getFares(query).then(
            (fares) => show(fares, ''),
            (e) => show(null, messageOf(e)),
        );
        return () => {
            isCurrent = false;
        };
    }, [key, tries]);
    const mine = result?.key === key ? result : null;
    const reload = () => setTries((n) => n + 1);
    return {
        fares: mine?.fares ?? null,
        error: mine?.error ?? '',
        isLoading: !!query && !mine,
        reload,
    };
}
