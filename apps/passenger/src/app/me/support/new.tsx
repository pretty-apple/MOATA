import {
    Button,
    Check,
    color,
    Failure,
    Field,
    Note,
    Screen,
    useIdempotencyKey,
    useTask,
    Text,
} from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useState } from 'react';
import { StyleSheet } from 'react-native';

import { createCase } from '../../../features/support/api';
import { buildCase, INQUIRIES, REPORTS } from '../../../features/support/support';

/** 문의와 불편 신고. 신고는 어느 운행인지 있어야 해서 이용 상세에서 들어올 때만 보인다. */
export default function NewCaseScreen() {
    const router = useRouter();
    const { tripId } = useLocalSearchParams<{ tripId?: string }>();
    const [category, setCategory] = useState('');
    const [text, setText] = useState('');
    const [plate, setPlate] = useState('');
    const { busy, error, run } = useTask();
    const keyOf = useIdempotencyKey();
    const body = buildCase({ category, body: text, plate, tripId });

    const handleSend = () =>
        run(async () => {
            if (!body) return;
            const { case_id } = await createCase(body, keyOf(body));
            router.replace({
                pathname: '/me/support/[caseId]',
                params: { caseId: case_id },
            });
        });
    const choose = ([code, name]: [string, string]) => (
        <Check
            key={code}
            label={name}
            checked={category === code}
            disabled={busy}
            onChange={() => setCategory(code)}
        />
    );

    return (
        <Screen
            title={tripId ? '이 운행 문의하기' : '문의하기'}
            onBack={() =>
                router.canGoBack()
                    ? router.back()
                    : router.replace('/me/support')
            }
            footer={
                <>
                    <Failure>{error}</Failure>
                    <Button
                        title="보내기"
                        busy={busy}
                        disabled={!body}
                        onPress={handleSend}
                    />
                </>
            }
        >
            <Text accessibilityRole="header" style={styles.heading}>
                무엇이 궁금하세요?
            </Text>
            {INQUIRIES.map(choose)}
            {tripId ? (
                <>
                    <Text accessibilityRole="header" style={styles.heading}>
                        불편했던 일 신고
                    </Text>
                    {REPORTS.map(choose)}
                </>
            ) : (
                <Note title="운행 중 불편을 신고하려면">
                    이용 내역에서 그 운행을 고른 뒤 신고해 주세요.
                </Note>
            )}
            {category === 'VEHICLE_MISMATCH' ? (
                <Field
                    label="실제로 온 차량 번호 (선택)"
                    value={plate}
                    onChangeText={setPlate}
                    maxLength={20}
                    placeholder="예: 12가 3456"
                    editable={!busy}
                />
            ) : null}
            <Field
                label="내용"
                value={text}
                onChangeText={setText}
                maxLength={2000}
                multiline
                placeholder="카드 번호나 비밀번호는 적지 마세요."
                editable={!busy}
            />
        </Screen>
    );
}

const styles = StyleSheet.create({
    heading: { fontSize: 17, fontWeight: '700', color: color.ink },
});
