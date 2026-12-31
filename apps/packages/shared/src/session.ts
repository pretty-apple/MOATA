import * as SecureStore from 'expo-secure-store';
import { useEffect, useState, useSyncExternalStore } from 'react';
import { Platform } from 'react-native';

import { createApi, type Store } from './api';

import { sumoHost } from './sumo-host';

const KEY = sumoHost ? `moata-sumo-${sumoHost}` : 'moata-session';

const store: Store = {
  async read() {
    try {
      const saved = Platform.OS === 'web' ? sessionStorage.getItem(KEY) : await SecureStore.getItemAsync(KEY);
      return saved ? JSON.parse(saved) : null;
    } catch {
      return null;
    }
  },
  async write(tokens) {
    if (Platform.OS === 'web') {
      if (tokens) sessionStorage.setItem(KEY, JSON.stringify(tokens));
      else sessionStorage.removeItem(KEY);
    } else if (tokens) await SecureStore.setItemAsync(KEY, JSON.stringify(tokens));
    else await SecureStore.deleteItemAsync(KEY);
  },
};

const BASE_URL = sumoHost ? `http://${sumoHost}:8780` : process.env.EXPO_PUBLIC_API_URL ?? Platform.select({ web: '', android: 'http://10.0.2.2:8000', default: 'http://localhost:8000' });
export const STREAM_URL = sumoHost ? `ws://${sumoHost}:8781` : process.env.EXPO_PUBLIC_API_URL?.replace(/^http/, 'ws').replace(/:8000$/, ':8001') || Platform.select({ android: 'ws://10.0.2.2:8001', default: 'ws://localhost:8001' });

export const socketUrl = (path: string) => `${BASE_URL.replace(/^http/, 'ws')}/api/v1${path}`;

export const fileUrl = (url: string) => (url.startsWith('/') ? `${BASE_URL}${url}` : url);

export function createSession(app: 'customer' | 'driver') {
  const api = createApi({ app, baseUrl: BASE_URL, store });
  const loaded = api.load();
  function useSession() {
    const [ready, setReady] = useState(false);
    useEffect(() => void loaded.then(() => setReady(true)), []);
    return { ready, tokens: useSyncExternalStore(api.subscribe, api.getTokens, () => null), session: useSyncExternalStore(api.subscribe, api.getSession, () => 0) };
  }
  return { api, useSession };
}

export const deviceName = Platform.OS === 'android' ? Platform.constants.Model : Platform.OS === 'ios' ? 'iPhone' : '브라우저';
