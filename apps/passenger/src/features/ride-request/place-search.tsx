import { Button, color, Failure, Field, Icon, Note, size, useTask, Text } from '@moata/shared';
import * as Location from 'expo-location';
import { useState } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';

import { listPlaces, type FoundPlace } from './api';
import type { Place } from './handoff';

type Props = { label: string; canUseHere?: boolean; disabled?: boolean; onChoose: (place: Place) => void };

export function PlaceSearch({ label, canUseHere, disabled = false, onChoose }: Props) {
  const [text, setText] = useState('');
  const [found, setFound] = useState<FoundPlace[] | null>(null);
  const [notice, setNotice] = useState('');
  const { busy, error, run } = useTask();

  const search = (by: () => Promise<Parameters<typeof listPlaces>[0] | null>) =>
    run(async () => {
      setNotice('');
      setFound(null);
      const target = await by();
      if (target) setFound(await listPlaces(target));
    });
  const searchText = () => (text.trim() ? search(async () => ({ query: text.trim() })) : undefined);
  const searchHere = () =>
    search(async () => {
      const refuse = (reason: string) => (setNotice(reason), null);
      if (!(await Location.requestForegroundPermissionsAsync()).granted) return refuse('휴대폰 설정에서 위치 사용을 허용하거나 장소를 검색해 주세요.');
      const here = await Location.getCurrentPositionAsync({ accuracy: Location.Accuracy.High }).catch(() => null);
      return here ? { lat: here.coords.latitude, lng: here.coords.longitude } : refuse('지금 위치를 찾지 못했어요. 장소를 검색해 주세요.');
    });

  return (
    <View style={styles.search}>
      <Field
        label={`${label} 검색`} value={text} onChangeText={setText} onSubmitEditing={searchText} returnKeyType="search" maxLength={100}
        placeholder="주소, 건물, 장소 이름" right={<Button small kind="soft" title="검색" busy={busy} disabled={!text.trim()} onPress={searchText} />}
      />
      {canUseHere ? <Button kind="soft" title="현 위치로 찾기" disabled={busy} onPress={searchHere} /> : null}
      <Failure>{error}</Failure>
      <View accessibilityLiveRegion="polite">
        {notice ? <Note title={notice} /> : found?.length === 0 ? <Note title="찾은 장소가 없어요.">다른 이름이나 주소로 검색해 주세요.</Note> : null}
      </View>
      {found?.map(({ is_in_service_area, ...place }, i) => (
        <Pressable
          key={i} onPress={() => onChoose({ name: place.name, address: place.address, lat: place.lat, lng: place.lng })} disabled={disabled || !is_in_service_area}
          accessibilityRole="button" accessibilityState={{ disabled: disabled || !is_in_service_area }} style={[styles.place, is_in_service_area ? null : styles.off]}>
          <Icon name="pin" />
          <View style={styles.text}>
            <Text style={styles.name}>{place.name}</Text>
            <Text style={styles.address}>{place.address}</Text>
            {is_in_service_area ? null : <Text style={styles.address}>아직 모아타를 부를 수 없는 지역이에요.</Text>}
          </View>
        </Pressable>
      ))}
    </View>
  );
}

const styles = StyleSheet.create({
  search: { gap: 12 },
  place: { minHeight: 56, paddingVertical: 10, flexDirection: 'row', alignItems: 'center', gap: 12, borderBottomWidth: 1, borderBottomColor: color.line },
  text: { flex: 1, minWidth: 0, gap: 3 },
  off: { opacity: 0.55 },
  name: { fontSize: size.item, fontWeight: '700', color: color.ink },
  address: { fontSize: size.note, color: color.sub },
});
