import { Button, color, Failure, useTask } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { StyleSheet, Text } from 'react-native';

import type { Place } from '../ride-request/handoff';
import { type Favorite, listFavorites, listRecents, type Recent } from './api';
import { PlaceRow } from './PlaceRow';
import { nameLabel, toPlace } from './places';

/** 출발지나 목적지를 검색하지 않고 고르는 즐겨찾기와 최근 장소(P02). 못 불러와도 검색은 할 수 있다. */
export function SavedPlaces({ onChoose }: { onChoose: (place: Place) => void }) {
    const router = useRouter();
    const [favorites, setFavorites] = useState<Favorite[]>([]);
    const [recents, setRecents] = useState<Recent[]>([]);
    const { busy, error, run } = useTask();
    const load = () =>
        run(async () => {
            const [saved, used] = await Promise.all([
                listFavorites(),
                listRecents(),
            ]);
            setFavorites(saved);
            setRecents(used);
        });
    useFocusEffect(useCallback(() => void load(), []));

    return (
        <>
            {favorites.length ? (
                <Text accessibilityRole="header" style={styles.heading}>
                    즐겨찾기
                </Text>
            ) : null}
            {favorites.map((one) => (
                <PlaceRow
                    key={one.favorite_place_id}
                    title={`${nameLabel(one.label)} · ${one.name}`}
                    address={one.address}
                    onPress={() => onChoose(toPlace(one))}
                />
            ))}
            {recents.length ? (
                <Text accessibilityRole="header" style={styles.heading}>
                    최근 이용한 곳
                </Text>
            ) : null}
            {recents.map((one) => (
                <PlaceRow
                    key={one.recent_place_id}
                    title={one.name}
                    address={one.address}
                    onPress={() => onChoose(toPlace(one))}
                />
            ))}
            {error ? (
                <>
                    <Failure>{`저장한 장소를 불러오지 못했어요. ${error}`}</Failure>
                    <Button
                        small
                        kind="soft"
                        title="다시 불러오기"
                        busy={busy}
                        onPress={load}
                    />
                </>
            ) : null}
            <Button
                small
                kind="plain"
                title="즐겨찾기 관리"
                onPress={() => router.push('/me/places')}
            />
        </>
    );
}

const styles = StyleSheet.create({
    heading: { fontSize: 15, fontWeight: '700', color: color.ink },
});
