import * as Location from 'expo-location';
import { useFocusEffect } from 'expo-router';
import { useCallback, useState, useSyncExternalStore } from 'react';
import { AppState } from 'react-native';

import { createTracker } from './tracker';

const EVERY_MS = 1000;

const newTracker = () =>
  createTracker({
    getPermission: Location.getForegroundPermissionsAsync,
    askPermission: Location.requestForegroundPermissionsAsync,
    watchPosition: (listen, canPrompt) => Location.watchPositionAsync({ accuracy: Location.Accuracy.High, timeInterval: EVERY_MS, distanceInterval: 0, mayShowUserSettingsDialog: canPrompt }, listen),
    watchHeading: (listen) => Location.watchHeadingAsync(listen),
  });

export function useTracker() {
  const [tracker] = useState(newTracker);
  useFocusEffect(
    useCallback(() => {
      if (AppState.currentState !== 'background') tracker.open();
      const watch = AppState.addEventListener('change', (state) => (state === 'active' ? tracker.open() : state === 'background' ? tracker.close() : undefined));
      return () => {
        watch.remove();
        tracker.close();
      };
    }, [tracker]),
  );
  return { ...useSyncExternalStore(tracker.subscribe, tracker.get, tracker.get), latest: () => tracker.get().found };
}
