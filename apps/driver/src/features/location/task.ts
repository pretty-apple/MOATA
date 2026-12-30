import { color } from '@moata/shared';
import * as Location from 'expo-location';
import * as TaskManager from 'expo-task-manager';
import { Platform } from 'react-native';

import { createBackground } from './background';

const TASK = 'moata-driver-location';

const background = createBackground<Location.LocationObject>({
  start: () =>
    Location.startLocationUpdatesAsync(TASK, {
      accuracy: Location.Accuracy.BestForNavigation,
      timeInterval: 1000,
      distanceInterval: 0,
      mayShowUserSettingsDialog: false,
      activityType: Location.ActivityType.AutomotiveNavigation,
      pausesUpdatesAutomatically: false,
      showsBackgroundLocationIndicator: true,
      foregroundService: {
        notificationTitle: '영업 중이에요',
        notificationBody: '배차와 승객 안내에 내 위치를 쓰고 있어요.',
        notificationColor: color.primary,
        killServiceOnDestroy: true,
      },
    }),
  stop: async () => {
    if (await Location.hasStartedLocationUpdatesAsync(TASK)) await Location.stopLocationUpdatesAsync(TASK);
  },
});

if (Platform.OS !== 'web')
  TaskManager.defineTask<{ locations: Location.LocationObject[] }>(TASK, async ({ data, error }) => {
    const newest = error ? undefined : data.locations.at(-1);
    if (newest) background.receive(newest);
  });

export const watchInBackground = Platform.OS === 'web' ? undefined : background.watch;
