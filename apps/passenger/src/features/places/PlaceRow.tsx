import { color, Icon, size, Text } from '@moata/shared';
import { Pressable, StyleSheet, View } from 'react-native';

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
            <Icon name="pin" />
            <View style={styles.text}>
                <Text style={styles.name}>{title}</Text>
                {address ? <Text style={styles.address}>{address}</Text> : null}
            </View>
        </Pressable>
    );
}

const styles = StyleSheet.create({
    place: {
        minHeight: 56,
        paddingVertical: 10,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 12,
        borderBottomWidth: 1,
        borderBottomColor: color.line,
    },
    text: { flex: 1, minWidth: 0, gap: 3 },
    name: { fontSize: size.item, fontWeight: '700', color: color.ink },
    address: { fontSize: size.note, color: color.sub },
});
