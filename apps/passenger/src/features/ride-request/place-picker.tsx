import { Button, color, Failure, Icon, Note, size, Text } from '@moata/shared';
import * as Location from 'expo-location';
import { useEffect, useState, useSyncExternalStore, type ReactNode } from 'react';
import { ActivityIndicator, Modal, StyleSheet, View } from 'react-native';

import { PinMap } from '../riding/map';
import { mapStart, type LatLng } from '../riding/map-props';
import { MapPage } from '../riding/parts';
import { listPlaces, messageOf } from './api';
import type { Place } from './handoff';
import { createPin } from './pin';
import { PlaceSearch } from './place-search';

type Props = {
  label: string; subtitle?: string; start: Place | null; near?: LatLng | null; canUseHere?: boolean;
  saved?: (choose: (place: Place) => void) => ReactNode; onConfirm: (place: Place) => void; onBack: () => void;
};

async function findHere() {
  if (!(await Location.getForegroundPermissionsAsync()).granted) return null;
  const found = await Location.getLastKnownPositionAsync();
  return found && { lat: found.coords.latitude, lng: found.coords.longitude };
}

export function PlacePicker({ label, subtitle, start, near, canUseHere, saved, onConfirm, onBack }: Props) {
  const [pin] = useState(() => createPin(start, listPlaces, messageOf));
  const { place, isBusy, notice, error } = useSyncExternalStore(pin.subscribe, pin.get);
  const [center, setCenter] = useState<LatLng>(() => start ?? near ?? mapStart(null));
  const [isSearching, setSearching] = useState(false);
  const [chosen, setChosen] = useState(0);
  useEffect(() => {
    if (start || near) return;
    const untouched = pin.get();
    findHere().then((here) => here && pin.get() === untouched && setCenter(mapStart(here)), () => {});
  }, []);
  const choose = (found: Place) => {
    pin.choose(found);
    setCenter({ ...found });
    setSearching(false);
    setChosen((count) => count + 1);
  };
  return (
    <MapPage
      title={`${label} 고르기`} subtitle={subtitle ?? '지도를 움직여 핀을 맞추거나 검색해 주세요.'} isMapSmall={isSearching} map={() => <PinMap center={center} onLift={pin.lift} onMove={pin.move} />} onBack={onBack}
      footer={<Button title={`${label}로 정하기`} disabled={!place} onPress={() => place && onConfirm(place)} />}>
      <View style={styles.place} accessibilityLiveRegion="polite">
        <Icon name="pin" />
        <View style={styles.text}>
          {isBusy ? <ActivityIndicator style={styles.busy} color={color.primary} accessibilityLabel="주소를 찾는 중" /> : null}
          {place ? <Text style={styles.name}>{place.name}</Text> : null}
          {place && place.address !== place.name ? <Text style={styles.address}>{place.address}</Text> : null}
          {notice ? <Note title={notice} /> : null}
          <Failure>{error}</Failure>
          {place || isBusy || notice || error ? null : <Text style={styles.address}>핀이 놓인 곳의 주소가 여기에 나와요.</Text>}
        </View>
      </View>
      {error ? <Button kind="soft" title="주소 다시 찾기" onPress={pin.retry} /> : null}
      <PlaceSearch key={chosen} label={label} canUseHere={canUseHere} onSearch={() => setSearching(true)} onChoose={choose} />
      {saved?.(choose)}
    </MapPage>
  );
}

export function PlacePickerModal(props: Props) {
  return (
    <Modal animationType="slide" statusBarTranslucent navigationBarTranslucent onRequestClose={props.onBack}>
      <PlacePicker {...props} />
    </Modal>
  );
}

const styles = StyleSheet.create({
  place: { minHeight: 44, flexDirection: 'row', alignItems: 'center', gap: 12 },
  text: { flex: 1, minWidth: 0, gap: 3 },
  busy: { alignSelf: 'flex-start' },
  name: { fontSize: size.item, fontWeight: '700', color: color.ink },
  address: { fontSize: size.note, color: color.sub },
});
