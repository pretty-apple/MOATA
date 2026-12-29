import { color } from '@moata/shared';
import { Pressable, StyleSheet, Text } from 'react-native';

type Props = {
    title: string;
    address: string | null;
    onPress?: () => void;
    hint?: string;
};

export function PlaceRow({ title, address, onPress, hint }: Props) {
    return (
        <Pressable
            onPress={onPress}
            disabled={!onPress}
            accessibilityRole={onPress ? 'button' : 'text'}
            accessibilityHint={hint}
            style={styles.place}
        >
            <Text style={styles.name}>{title}</Text>
            {address ? <Text style={styles.address}>{address}</Text> : null}
        </Pressable>
    );
}

const styles = StyleSheet.create({
    place: {
        minHeight: 56,
        padding: 14,
        gap: 4,
        justifyContent: 'center',
        borderWidth: 1,
        borderColor: color.line,
        borderRadius: 12,
    },
    name: { fontSize: 15, fontWeight: '700', color: color.ink },
    address: { fontSize: 13, color: color.sub },
});
