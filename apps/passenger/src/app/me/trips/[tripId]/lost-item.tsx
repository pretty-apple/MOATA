import {
    Button,
    Failure,
    Field,
    Screen,
    useIdempotencyKey,
    useTask,
} from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useState } from 'react';

import { readPaidAt } from '../../../../features/pay/tasks';
import { createLostItem } from '../../../../features/support/api';
import { buildLostItem } from '../../../../features/support/support';

const EMPTY = { name: '', features: '', location: '', date: '', time: '' };

/** 두고 내린 물건 접수. 접수하면 문의가 하나 생기고, 진행 상태는 거기서 본다. */
export default function LostItemScreen() {
    const router = useRouter();
    const { tripId } = useLocalSearchParams<{ tripId: string }>();
    const [draft, setDraft] = useState(EMPTY);
    const { busy, error, run } = useTask();
    const keyOf = useIdempotencyKey();
    const lostAt = readPaidAt(draft.date, draft.time);
    const hasBadTime = !lostAt && !!(draft.date.trim() || draft.time.trim());
    const body = hasBadTime ? null : buildLostItem({ ...draft, lostAt });

    const set = (name: keyof typeof EMPTY) => (value: string) =>
        setDraft((old) => ({ ...old, [name]: value }));
    const handleSend = () =>
        run(async () => {
            if (!body) return;
            const { case_id } = await createLostItem(tripId, body, keyOf(body));
            router.replace({
                pathname: '/me/support/[caseId]',
                params: { caseId: case_id },
            });
        });

    return (
        <Screen
            title="물건을 두고 내렸어요"
            subtitle="아는 만큼만 적어 주세요. 답변은 문의 내역에서 볼 수 있어요."
            onBack={() =>
                router.canGoBack() ? router.back() : router.replace('/me/trips')
            }
            footer={
                <>
                    <Failure>{error}</Failure>
                    <Button
                        title="접수하기"
                        busy={busy}
                        disabled={!body}
                        onPress={handleSend}
                    />
                </>
            }
        >
            <Field
                label="물건 이름"
                value={draft.name}
                onChangeText={set('name')}
                maxLength={100}
                placeholder="예: 검은 우산"
                editable={!busy}
            />
            <Field
                label="특징 (선택)"
                value={draft.features}
                onChangeText={set('features')}
                maxLength={500}
                placeholder="색, 크기, 붙어 있는 것"
                multiline
                editable={!busy}
            />
            <Field
                label="둔 곳 (선택)"
                value={draft.location}
                onChangeText={set('location')}
                maxLength={200}
                placeholder="예: 뒷좌석 오른쪽"
                editable={!busy}
            />
            <Field
                label="잃어버린 날짜 (선택)"
                value={draft.date}
                onChangeText={set('date')}
                keyboardType="numbers-and-punctuation"
                placeholder="2026-12-28"
                editable={!busy}
            />
            <Field
                label="잃어버린 시각 (선택)"
                value={draft.time}
                onChangeText={set('time')}
                keyboardType="numbers-and-punctuation"
                placeholder="18:30"
                editable={!busy}
                hint={
                    hasBadTime
                        ? '날짜는 2026-12-28, 시각은 18:30처럼 둘 다 적거나 비워 주세요.'
                        : undefined
                }
            />
        </Screen>
    );
}
