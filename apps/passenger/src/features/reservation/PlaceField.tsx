import { Button, color, Text } from '@moata/shared';
import { useState } from 'react';
import { StyleSheet, View } from 'react-native';

import type { Place } from '../ride-request/handoff';
import { PlacePickerModal } from '../ride-request/place-picker';

type Props = {
    label: string;
    place: Place | null;
    busy: boolean;
    onChange: (place: Place | null) => void;
    isOptional?: boolean;
};

/** 고른 장소를 보여 주고, 바꿀 때만 지도를 연다. */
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
                    title={`${label} ${place ? '바꾸기' : '추가'}`}
                    disabled={busy}
                    onPress={() => setIsFinding(true)}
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
                <PlacePickerModal
                    label={label}
                    start={place}
                    onConfirm={(found) => {
                        onChange(found);
                        setIsFinding(false);
                    }}
                    onBack={() => setIsFinding(false)}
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
