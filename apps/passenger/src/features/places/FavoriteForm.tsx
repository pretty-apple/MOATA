import { Button, color, Text } from '@moata/shared';
import { useState } from 'react';
import { StyleSheet, View } from 'react-native';

import { PlaceSearch } from '../ride-request/place-search';
import { PlaceRow } from './PlaceRow';
import { type Draft, LABELS } from './places';

type Props = {
    title: string;
    start: Draft;
    busy: boolean;
    canSave: (draft: Draft) => boolean;
    onSave: (draft: Draft) => void;
    onClose: () => void;
};

/** 즐겨찾기 등록과 수정. 장소 이름은 기사에게도 보이므로 별명을 받지 않고 검색한 이름을 쓴다. */
export function FavoriteForm({
    title,
    start,
    busy,
    canSave,
    onSave,
    onClose,
}: Props) {
    const [draft, setDraft] = useState(start);
    const [isFinding, setIsFinding] = useState(!start.place);
    const { label, place } = draft;
    return (
        <View style={styles.form}>
            <Text accessibilityRole="header" style={styles.heading}>
                {title}
            </Text>
            <View style={styles.labels}>
                {LABELS.map(([code, name]) => (
                    <Button
                        key={code}
                        small
                        kind={label === code ? 'primary' : 'soft'}
                        title={name}
                        disabled={busy}
                        onPress={() => setDraft({ ...draft, label: code })}
                    />
                ))}
            </View>
            {place ? <PlaceRow title={place.name} address={place.address} /> : null}
            {isFinding ? (
                <PlaceSearch
                    label="장소"
                    canUseHere
                    onChoose={(found) => {
                        setDraft({ ...draft, place: found });
                        setIsFinding(false);
                    }}
                />
            ) : (
                <Button
                    small
                    kind="plain"
                    title="다른 장소로 바꾸기"
                    disabled={busy}
                    onPress={() => setIsFinding(true)}
                />
            )}
            <Button
                title="저장하기"
                busy={busy}
                disabled={!canSave(draft)}
                onPress={() => onSave(draft)}
            />
            <Button
                kind="plain"
                title="닫기"
                disabled={busy}
                onPress={onClose}
            />
        </View>
    );
}

const styles = StyleSheet.create({
    form: {
        padding: 16,
        gap: 14,
        borderWidth: 1,
        borderColor: color.line,
        borderRadius: 12,
    },
    heading: { fontSize: 17, fontWeight: '700', color: color.ink },
    labels: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
});
