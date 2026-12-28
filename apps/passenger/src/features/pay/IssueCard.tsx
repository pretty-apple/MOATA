import { IssueBillingKey } from '@portone/react-native-sdk';
import { useState } from 'react';
import { StyleSheet, View } from 'react-native';

import { buildIssueRequest, finishIssue, type IssueCardProps } from './api';

/** 휴대폰: 화면 안에 카드 등록 창을 연다. 카드사 앱으로 넘어갔다 돌아오는 일은 SDK가 한다. */
export function IssueCard({
    settings,
    contact,
    onDone,
    onFail,
}: IssueCardProps) {
    const [request] = useState(() => buildIssueRequest(settings, contact)); // 다시 그려도 같은 요청을 쓴다
    return (
        <View style={styles.window}>
            <IssueBillingKey
                request={request}
                onComplete={(issued) => finishIssue(issued, { onDone, onFail })}
                onError={(e) => onFail(e.message)}
            />
        </View>
    );
}

const styles = StyleSheet.create({ window: { height: 560 } });
