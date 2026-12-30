import { Button, Check, color, Failure, useTask } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { StyleSheet, Text } from 'react-native';

import { type Card, listCards } from '../pay/api';
import { nameCard } from '../pay/cards';

/** 화면에 돌아올 때마다 카드를 다시 불러온다. 고른 카드가 없어졌으면 기본 카드로 바꾼다. */
export function useCards() {
    const [cards, setCards] = useState<Card[] | null>(null);
    const [cardId, setCardId] = useState('');
    const { error, run } = useTask();
    const load = () =>
        run(async () => {
            const found = await listCards();
            const main = found.find((card) => card.is_default) ?? found[0];
            setCards(found);
            setCardId((old) =>
                found.some((card) => card.method_id === old)
                    ? old
                    : (main?.method_id ?? ''),
            );
        });
    useFocusEffect(useCallback(() => void load(), []));
    return { cards, cardId, setCardId, error, load };
}

type Props = { choice: ReturnType<typeof useCards>; busy: boolean };

export function CardChoice({ choice, busy }: Props) {
    const router = useRouter();
    const { cards, cardId, setCardId, error, load } = choice;
    return (
        <>
            <Text accessibilityRole="header" style={styles.heading}>
                결제할 카드
            </Text>
            {cards?.map((card) => (
                <Check
                    key={card.method_id}
                    label={nameCard(card)}
                    checked={cardId === card.method_id}
                    disabled={busy}
                    onChange={() => setCardId(card.method_id)}
                />
            ))}
            {error ? (
                <>
                    <Failure>{error}</Failure>
                    <Button
                        kind="soft"
                        title="카드 다시 불러오기"
                        onPress={load}
                    />
                </>
            ) : null}
            {cards ? (
                <Button
                    kind="soft"
                    title={cards.length ? '카드 추가·관리' : '카드 등록하기'}
                    disabled={busy}
                    onPress={() => router.push('/me/pay')}
                />
            ) : null}
        </>
    );
}

const styles = StyleSheet.create({
    heading: { fontSize: 17, fontWeight: '700', color: color.ink },
});
