import { Button, color, Text } from '@moata/shared';
import { useState } from 'react';
import { StyleSheet, View } from 'react-native';

import type { Place } from '../ride-request/handoff';
import { PlaceSearch } from '../ride-request/place-search';

type Props = {
    label: string;
    place: Place | null;
    busy: boolean;
    onChange: (place: Place | null) => void;
    isOptional?: boolean;
};

/** 고른 장소를 보여 주고, 바꿀 때만 검색을 연다. */
export function PlaceField({ label, place, busy, onChange, isOptional }: Props) {
    const [isFinding, setIsFinding] = useState(false);
    return (
        <View style={styles.field}>
            <Text style={styles.label}>{label}</Text>
            <Text style={styles.name}>{place?.name ?? '없음'}</Text>
            {place?.address ? (
                <Text style={styles.address}>{place.address}</Text>
            ) : null}
            <View style={styles.actions}>
                <Button
                    small
                    kind="soft"
                    title={
                        isFinding
                            ? '검색 닫기'
                            : `${label} ${place ? '바꾸기' : '추가'}`
                    }
                    disabled={busy}
                    onPress={() => setIsFinding(!isFinding)}
                />
                {isOptional && place ? (
                    <Button
                        small
                        kind="plain"
                        title={`${label} 빼기`}
                        disabled={busy}
                        onPress={() => onChange(null)}
                    />
                ) : null}
            </View>
            {isFinding ? (
                <PlaceSearch
                    label={label}
                    disabled={busy}
                    onChoose={(found) => {
                        onChange(found);
                        setIsFinding(false);
                    }}
                />
            ) : null}
        </View>
    );
}

const styles = StyleSheet.create({
    field: {
        padding: 14,
        gap: 6,
        borderWidth: 1,
        borderColor: color.line,
        borderRadius: 12,
    },
    label: { fontSize: 13, fontWeight: '700', color: color.sub },
    name: { fontSize: 15, fontWeight: '700', color: color.ink },
    address: { fontSize: 13, color: color.sub },
    actions: { flexDirection: 'row', flexWrap: 'wrap', gap: 8, marginTop: 4 },
});
