import { Button, Failure, Note, Rows, Screen, useTask, color } from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { type CaseDetail, getCase } from '../../../features/support/api';
import { nameCategory, STATUS } from '../../../features/support/support';

const at = (time: string) =>
    new Date(time).toLocaleString('ko-KR', {
        dateStyle: 'medium',
        timeStyle: 'short',
    });

export default function CaseScreen() {
    const { caseId } = useLocalSearchParams<{ caseId: string }>();
    return <CaseView key={caseId} caseId={caseId} />;
}

/** 보낸 문의와 답변. */
function CaseView({ caseId }: { caseId: string }) {
    const router = useRouter();
    const [found, setFound] = useState<CaseDetail | null>(null);
    const { busy, error, run } = useTask();
    const load = () => run(async () => setFound(await getCase(caseId)));
    useFocusEffect(useCallback(() => void load(), []));

    return (
        <Screen
            title="문의 내용"
            onBack={() =>
                router.canGoBack()
                    ? router.back()
                    : router.replace('/me/support')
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
                    <Rows
                        items={[
                            ['접수 번호', found.case_no],
                            ['종류', nameCategory(found.category)],
                            ['상태', STATUS[found.status]],
                            ['보낸 시각', at(found.created_at)],
                        ]}
                    />
                    <Note title="보낸 내용">{found.body}</Note>
                    {found.replies.map((reply) => (
                        <Note
                            key={reply.reply_id}
                            title={
                                reply.sent_at
                                    ? `답변 · ${at(reply.sent_at)}`
                                    : '답변'
                            }
                        >
                            {reply.body}
                        </Note>
                    ))}
                    {found.result_summary ? (
                        <Note title="처리 결과">{found.result_summary}</Note>
                    ) : null}
                    {found.replies.length || found.result_summary ? null : (
                        <Note title="확인하고 있어요">
                            답변이 오면 이 화면에 보여요.
                        </Note>
                    )}
                    {found.trip_id ? (
                        <Button
                            kind="soft"
                            title="문의한 운행 보기"
                            onPress={() =>
                                router.push({
                                    pathname: '/me/trips/[tripId]/detail',
                                    params: { tripId: found.trip_id! },
                                })
                            }
                        />
                    ) : null}
                </>
            ) : null}
        </Screen>
    );
}
