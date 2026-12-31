import * as Location from 'expo-location';
import { useFocusEffect } from 'expo-router';
import { useCallback, useRef, useState } from 'react';
import { AppState, Linking } from 'react-native';

import { listPlaces } from '../ride-request/api';
import { districtOf, inTime } from './home';

const FRESH_MS = 60_000;
const WAIT_MS = 10_000;
export type Here = { state: 'FINDING' | 'OFF' | 'FAILED' } | { state: 'FOUND'; district: string };

export function useHere(canAsk: boolean) {
  const [here, setHere] = useState<Here>({ state: 'FINDING' });
  const turn = useRef(0);

  const find = useCallback(async (isPressed: boolean) => {
    if (process.env.EXPO_PUBLIC_SUMO === '1') {
      setHere({ state: 'FOUND', district: '잠실' });
      return;
    }
    const mine = ++turn.current;
    const show = (next: Here) => {
      if (mine === turn.current) setHere(next);
    };
    try {
      let permission = await Location.getForegroundPermissionsAsync();
      if (!permission.granted && permission.canAskAgain && (isPressed || (canAsk && permission.status === 'undetermined'))) permission = await Location.requestForegroundPermissionsAsync();
      else if (!permission.granted && isPressed) await Linking.openSettings();
      if (!permission.granted) return show({ state: 'OFF' });
      const found = (await Location.getLastKnownPositionAsync({ maxAge: FRESH_MS })) ?? (await inTime(Location.getCurrentPositionAsync({ accuracy: Location.Accuracy.Balanced }), WAIT_MS));
      const [place] = await listPlaces({ lat: found.coords.latitude, lng: found.coords.longitude });
      const district = districtOf(place?.address);
      show(district ? { state: 'FOUND', district } : { state: 'FAILED' });
    } catch {
      show({ state: 'FAILED' });
    }
  }, [canAsk]);

  useFocusEffect(
    useCallback(() => {
      void find(false);
      const watch = AppState.addEventListener('change', (state) => state === 'active' && void find(false));
      return () => {
        turn.current++;
        watch.remove();
      };
    }, [find]),
  );

  return { here, retry: () => void find(true) };
}
