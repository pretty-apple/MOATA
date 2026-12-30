import { Button, color, Failure, Note, Screen, useTask, Text } from '@moata/shared';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import {
    createFavorite,
    deleteFavorite,
    deleteRecent,
    type Favorite,
    listFavorites,
    listRecents,
    type Recent,
    updateFavorite,
} from '../../features/places/api';
import { FavoriteForm } from '../../features/places/FavoriteForm';
import { PlaceRow } from '../../features/places/PlaceRow';
import {
    buildFavorite,
    buildFavoriteEdit,
    canSave,
    type Draft,
    nameLabel,
    toPlace,
} from '../../features/places/places';

type Loaded = { favorites: Favorite[]; recents: Recent[] };
type Open = { id: string; old: Favorite | null; start: Draft };

const NEW: Open = { id: 'new', old: null, start: { label: null, place: null } };

/** 즐겨찾는 장소와 최근 이용한 곳. 여기서 지워도 이미 한 호출과 이용 내역은 그대로다. */
export default function PlacesScreen() {
    const router = useRouter();
    const [data, setData] = useState<Loaded | null>(null);
    const [open, setOpen] = useState<Open | null>(null);
    const loading = useTask();
    const saving = useTask();

    const refresh = async () => {
        const [favorites, recents] = await Promise.all([
            listFavorites(),
            listRecents(),
        ]);
        setData({ favorites, recents });
    };
    const load = () => loading.run(refresh);
    useFocusEffect(useCallback(() => void load(), []));

    const change = (request: () => Promise<void>) =>
        saving.run(async () => {
            await request();
            setOpen(null);
            await refresh();
        });
    const handleSave = ({ old }: Open, draft: Draft) =>
        change(async () => {
            if (old) {
                const changes = buildFavoriteEdit(old, draft);
                if (changes) await updateFavorite(old.favorite_place_id, changes);
                return;
            }
            const created = buildFavorite(draft);
            if (created) await createFavorite(created);
        });

    const form = open ? (
        <FavoriteForm
            key={open.id}
            title={open.old ? '즐겨찾기 고치기' : '즐겨찾기 추가'}
            start={open.start}
            busy={saving.busy}
            canSave={(draft) =>
                !!(open.old
                    ? buildFavoriteEdit(open.old, draft)
                    : buildFavorite(draft))
            }
            onSave={(draft) => handleSave(open, draft)}
            onClose={() => setOpen(null)}
        />
    ) : null;

    return (
        <Screen
            title="즐겨찾는 장소"
            subtitle="호출할 때 검색하지 않고 바로 고를 수 있어요."
            onBack={() =>
                router.canGoBack() ? router.back() : router.replace('/me')
            }
        >
            <Failure>{saving.error}</Failure>
            {loading.error ? (
                <>
                    <Failure>{loading.error}</Failure>
                    <Button kind="soft" title="다시 불러오기" onPress={load} />
                </>
            ) : null}
            {!data && loading.busy ? (
                <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
            ) : null}
            {data ? (
                <>
                    {data.favorites.length ? null : (
                        <Note title="아직 즐겨찾는 장소가 없어요." />
                    )}
                    {data.favorites.map((one) =>
                        open?.id === one.favorite_place_id ? (
                            form
                        ) : (
                            <View key={one.favorite_place_id} style={styles.item}>
                                <PlaceRow
                                    title={`${nameLabel(one.label)} · ${one.name}`}
                                    address={one.address}
                                />
                                <View style={styles.actions}>
                                    <Button
                                        small
                                        kind="soft"
                                        title="고치기"
                                        disabled={saving.busy}
                                        onPress={() =>
                                            setOpen({
                                                id: one.favorite_place_id,
                                                old: one,
                                                start: {
                                                    label: one.label,
                                                    place: toPlace(one),
                                                },
                                            })
                                        }
                                    />
                                    <Button
                                        small
                                        kind="plain"
                                        title="지우기"
                                        disabled={saving.busy}
                                        onPress={() =>
                                            change(() =>
                                                deleteFavorite(
                                                    one.favorite_place_id,
                                                ),
                                            )
                                        }
                                    />
                                </View>
                            </View>
                        ),
                    )}
                    {open && !open.old ? (
                        form
                    ) : (
                        <Button
                            kind="soft"
                            title="즐겨찾기 추가"
                            disabled={saving.busy}
                            onPress={() => setOpen(NEW)}
                        />
                    )}
                    <Text accessibilityRole="header" style={styles.heading}>
                        최근 이용한 곳
                    </Text>
                    {data.recents.length ? null : (
                        <Note title="운행을 마치면 출발지와 목적지가 여기에 보여요." />
                    )}
                    {data.recents.map((one) => (
                        <View key={one.recent_place_id} style={styles.item}>
                            <PlaceRow title={one.name} address={one.address} />
                            <View style={styles.actions}>
                                {canSave(one, data.favorites) ? (
                                    <Button
                                        small
                                        kind="soft"
                                        title="즐겨찾기에 추가"
                                        disabled={saving.busy}
                                        onPress={() =>
                                            setOpen({
                                                id: one.recent_place_id,
                                                old: null,
                                                start: {
                                                    label: null,
                                                    place: toPlace(one),
                                                },
                                            })
                                        }
                                    />
                                ) : null}
                                <Button
                                    small
                                    kind="plain"
                                    title="지우기"
                                    disabled={saving.busy}
                                    onPress={() =>
                                        change(() =>
                                            deleteRecent(one.recent_place_id),
                                        )
                                    }
                                />
                            </View>
                        </View>
                    ))}
                </>
            ) : null}
        </Screen>
    );
}

const styles = StyleSheet.create({
    item: { gap: 8 },
    actions: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
    heading: {
        marginTop: 4,
        fontSize: 17,
        fontWeight: '700',
        color: color.ink,
    },
});
