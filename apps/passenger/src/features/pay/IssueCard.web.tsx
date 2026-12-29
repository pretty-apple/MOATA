import { requestIssueBillingKey } from '@portone/browser-sdk/v2';
import { useEffect, useRef } from 'react';

import { buildIssueRequest, finishIssue, type IssueCardProps } from './api';

/** 브라우저(npm run web): 포트원이 화면 위에 카드 등록 창을 띄운다. */
export function IssueCard({
    settings,
    contact,
    onDone,
    onFail,
}: IssueCardProps) {
    const opened = useRef(false);
    useEffect(() => {
        if (opened.current) return;
        opened.current = true;
        requestIssueBillingKey(buildIssueRequest(settings, contact)).then(
            (issued) => finishIssue(issued, { onDone, onFail }),
            (e: Error) => onFail(e.message),
        );
    }, []);
    return null;
}
