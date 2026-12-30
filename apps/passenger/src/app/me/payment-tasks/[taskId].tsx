import { Button, Failure, Note, Rows, Screen, useTask, color } from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { getPaymentTask, type PaymentTask } from '../../../features/pay/api';
import { won } from '../../../features/pay/fare';
import { describeState, describeTask, isOpen } from '../../../features/pay/tasks';

const POLL_MS = 3000;
const at = (time: string) =>
    new Date(time).toLocaleString('ko-KR', {
        dateStyle: 'medium',
        timeStyle: 'short',
    });

export default function PaymentTaskScreen() {
    const { taskId } = useLocalSearchParams<{ taskId: string }>();
    return <TaskResult key={taskId} taskId={taskId} />;
}

/** 카드 변경과 이중 결제 신고가 어디까지 됐는지. */
function TaskResult({ taskId }: { taskId: string }) {
    const router = useRouter();
    const [task, setTask] = useState<PaymentTask | null>(null);
    const { busy, error, run } = useTask();
    const load = () => run(async () => setTask(await getPaymentTask(taskId)));
    useFocusEffect(useCallback(() => void load(), [taskId]));

    // 신고는 사람이 확인해서 오래 걸린다. 몇 초면 끝나는 작업만 저절로 다시 묻는다
    const isWaiting =
        !!task && isOpen(task) && task.kind !== 'DUPLICATE_CORRECTION';
    useFocusEffect(
        useCallback(() => {
            if (!isWaiting || busy || error) return;
            const timer = setTimeout(() => void load(), POLL_MS);
            return () => clearTimeout(timer);
        }, [isWaiting, busy, error]),
    );

    const back = () =>
        router.canGoBack() ? router.back() : router.replace('/me/trips');
    const now = task && describeTask(task);
    return (
        <Screen
            title={now?.title ?? '처리 결과'}
            onBack={back}
            footer={
                task ? (
                    <Button kind="soft" title="돌아가기" onPress={back} />
                ) : null
            }
        >
            {error ? (
                <>
                    <Failure>{error}</Failure>
                    <Button kind="soft" title="다시 불러오기" onPress={load} />
                </>
            ) : null}
            {!task && busy ? (
                <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
            ) : null}
            {task && now ? (
                <>
                    <Note title={describeState(task)}>{now.body}</Note>
                    {isWaiting && !error ? (
                        <ActivityIndicator color={color.primary} accessibilityLabel="처리 중" />
                    ) : null}
                    <Rows
                        items={[
                            ...(task.amount_krw === null
                                ? []
                                : [
                                      ['앱 결제 금액', won(task.amount_krw)] as [
                                          string,
                                          string,
                                      ],
                                  ]),
                            ['요청한 시각', at(task.requested_at)],
                            ...(task.completed_at
                                ? [
                                      ['끝난 시각', at(task.completed_at)] as [
                                          string,
                                          string,
                                      ],
                                  ]
                                : []),
                        ]}
                    />
                    {isOpen(task) && !isWaiting ? (
                        <Button
                            kind="soft"
                            title="결과 다시 확인"
                            busy={busy}
                            onPress={load}
                        />
                    ) : null}
                </>
            ) : null}
        </Screen>
    );
}
