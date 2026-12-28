import { Button, Check, Field } from '@moata/shared';
import { useState } from 'react';

import type { Card, CardEdit } from './api';
import { buildCardEdit } from './cards';

type Props = {
    card: Card;
    busy: boolean;
    onSave: (changes: CardEdit) => void;
    onClose: () => void;
};

/** 카드 별명과 기본 카드. 기본 카드는 바꾸기만 하고, 없앨 수는 없다. */
export function EditCard({ card, busy, onSave, onClose }: Props) {
    const [label, setLabel] = useState(card.label ?? '');
    const [isDefault, setIsDefault] = useState(card.is_default);
    const changes = buildCardEdit(card, label, isDefault);
    return (
        <>
            <Field
                label="카드 별명"
                value={label}
                onChangeText={setLabel}
                maxLength={30}
                placeholder="예: 생활비 카드"
                editable={!busy}
            />
            <Check
                label={
                    card.is_default
                        ? '지금 기본 카드예요'
                        : '기본 카드로 쓰기 (다음 호출부터)'
                }
                checked={isDefault}
                disabled={busy || card.is_default}
                onChange={setIsDefault}
            />
            <Button
                kind="soft"
                title="저장하기"
                busy={busy}
                disabled={!changes}
                onPress={() => changes && onSave(changes)}
            />
            <Button
                kind="plain"
                title="닫기"
                disabled={busy}
                onPress={onClose}
            />
        </>
    );
}
