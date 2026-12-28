import type { Card, CardEdit } from './api';

const LOCKED = {
    IN_USE: '지금 이용 중인 카드라 고치거나 지울 수 없어요.',
    UNPAID: '아직 내지 않은 요금에 연결된 카드라 고치거나 지울 수 없어요.',
};
export const describeLock = (card: Pick<Card, 'locked_reason'>) =>
    card.locked_reason ? LOCKED[card.locked_reason] : '';

export function nameCard(
    card: Pick<Card, 'label' | 'card_company' | 'last_four'>,
): string {
    const plain = `${card.card_company} ${card.last_four}`;
    return card.label ? `${card.label} (${plain})` : plain;
}

/** 바뀐 것만 보낸다. 바뀐 것이 없으면 null. 별명을 비우면 지운다. */
export function buildCardEdit(
    card: Pick<Card, 'label' | 'is_default'>,
    text: string,
    isDefault: boolean,
): CardEdit | null {
    const label = text.trim() || null;
    const changes: CardEdit = {
        ...(label !== card.label ? { label } : {}),
        ...(isDefault && !card.is_default ? { is_default: true } : {}),
    };
    return Object.keys(changes).length ? changes : null;
}
