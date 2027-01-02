import Constants from 'expo-constants';
import { randomUUID } from 'expo-crypto';
import * as SecureStore from 'expo-secure-store';
import { useEffect } from 'react';
import { Platform } from 'react-native';

import type { Api } from './api';

const DEVICE_KEY = 'moata-device';

async function readDeviceId(): Promise<string> {
  const saved = await SecureStore.getItemAsync(DEVICE_KEY);
  if (saved) return saved;
  const created = `dev_${randomUUID()}`;
  await SecureStore.setItemAsync(DEVICE_KEY, created);
  return created;
}

export function usePushToken(app: 'customer' | 'driver', api: Api, loggedIn: boolean) {
  useEffect(() => {
    if (!loggedIn || Platform.OS === 'web') return;
    let ended = false;
    let stop = () => {};

    async function start() {
      const push = await import('expo-notifications');
      if (Platform.OS === 'android') await push.setNotificationChannelAsync('default', { name: '알림', importance: push.AndroidImportance.HIGH });
      if (!(await push.requestPermissionsAsync()).granted || ended) return;
      const deviceId = await readDeviceId();
      let sending: Promise<unknown> = Promise.resolve();
      const send = (token: unknown) => {
        sending = sending
          .then(() => ended || api.request('POST', `/${app}/me/push-tokens`, {
            body: { device_id: deviceId, platform: Platform.OS.toUpperCase(), push_token: token, app_version: Constants.expoConfig?.version },
          }))
          .catch(() => {});
      };
      if (ended) return;
      const listener = push.addPushTokenListener((token) => send(token.data));
      stop = () => listener.remove();
      send((await push.getDevicePushTokenAsync()).data);
    }

    start().catch(() => {});
    return () => {
      ended = true;
      stop();
    };
  }, [app, api, loggedIn]);
}

export function usePushTap(ready: boolean, open: (target: { type: string; id: string } | null, noticeId?: string) => void) {
  useEffect(() => {
    if (!ready || Platform.OS === 'web') return;
    let ended = false;
    let stop = () => {};

    async function start() {
      const push = await import('expo-notifications');
      if (ended) return;
      const take = () => {
        const tapped = push.getLastNotificationResponse();
        if (!tapped) return;
        push.clearLastNotificationResponse();
        const { target_type: type, target_id: id, notification_id: noticeId } = tapped.notification.request.content.data ?? {};
        open(typeof type === 'string' && typeof id === 'string' ? { type, id } : null, typeof noticeId === 'string' ? noticeId : undefined);
      };
      const listener = push.addNotificationResponseReceivedListener(take);
      stop = () => listener.remove();
      take();
    }

    start().catch(() => {});
    return () => {
      ended = true;
      stop();
    };
  }, [ready]);
}
