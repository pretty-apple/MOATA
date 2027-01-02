import { Button, Check, color, Failure, useTask, Text } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { StyleSheet } from 'react-native';

import { type Card, listCards } from '../pay/api';
import { nameCard } from '../pay/cards';
import { createLatest } from './latest';

/** 화면에 돌아올 때마다 카드를 다시 불러온다. 고른 카드가 없어졌으면 기본 카드로 바꾼다. */
export function useCards() {
    const [cards, setCards] = useState<Card[] | null>(null);
    const [cardId, setCardId] = useState('');
    const { error, run } = useTask();
    const [latest] = useState(() => createLatest(listCards));
    const load = () => {
        latest.ask(); // run은 앞선 조회가 끝나기 전이면 아무것도 하지 않는다
        return run(async () => {
            const found = await latest.read();
            const main = found.find((card) => card.is_default) ?? found[0];
            setCards(found);
            setCardId((old) =>
                found.some((card) => card.method_id === old)
                    ? old
                    : (main?.method_id ?? ''),
            );
        });
    };
    useFocusEffect(useCallback(() => void load(), []));
    return { cards, cardId, setCardId, error, load };
}

type Props = {
    choice: ReturnType<typeof useCards>;
    busy: boolean;
    onSite?: { isOn: boolean; onChange: (isOn: boolean) => void };
};

export function CardChoice({ choice, busy, onSite }: Props) {
    const router = useRouter();
    const { cards, cardId, setCardId, error, load } = choice;
    return (
        <>
            <Text accessibilityRole="header" style={styles.heading}>
                {onSite ? '결제 방법' : '결제할 카드'}
            </Text>
            {onSite ? (
                <Check
                    label="현장 결제 (내릴 때 기사님께 내기)"
                    checked={onSite.isOn}
                    disabled={busy}
                    onChange={() => onSite.onChange(true)}
                />
            ) : null}
            {cards?.map((card) => (
                <Check
                    key={card.method_id}
                    label={nameCard(card)}
                    checked={!onSite?.isOn && cardId === card.method_id}
                    disabled={busy}
                    onChange={() => {
                        setCardId(card.method_id);
                        onSite?.onChange(false);
                    }}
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
