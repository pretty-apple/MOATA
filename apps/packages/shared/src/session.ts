import * as SecureStore from 'expo-secure-store';
import { useEffect, useState, useSyncExternalStore } from 'react';
import { Platform } from 'react-native';

import { createApi, type Store } from './api';

const KEY = 'moata-session';

// 브라우저는 화면을 확인할 때만 쓴다. 실제 앱은 기기의 암호화 저장소에 둔다
const store: Store = {
  async read() {
    try {
      const saved = Platform.OS === 'web' ? sessionStorage.getItem(KEY) : await SecureStore.getItemAsync(KEY);
      return saved ? JSON.parse(saved) : null;
    } catch {
      return null; // 다른 기기에서 복원하면 못 읽을 수 있다. 다시 로그인하면 된다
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

// 안드로이드 에뮬레이터에서 내 컴퓨터는 10.0.2.2다. 브라우저는 metro.js가 같은 주소로 넘겨 준다
const BASE_URL = process.env.EXPO_PUBLIC_API_URL ?? Platform.select({ web: '', android: 'http://10.0.2.2:8000', default: 'http://localhost:8000' });

export function createSession(app: 'customer' | 'driver') {
  const api = createApi({ app, baseUrl: BASE_URL, store });
  const loaded = api.load();
  /** ready가 false면 저장된 로그인을 아직 읽는 중이다. */
  function useSession() {
    const [ready, setReady] = useState(false);
    useEffect(() => void loaded.then(() => setReady(true)), []);
    return { ready, tokens: useSyncExternalStore(api.subscribe, api.getTokens, () => null) };
  }
  return { api, useSession };
}

/** 로그인 이력에 보일 이름. */
export const deviceName = Platform.OS === 'android' ? Platform.constants.Model : Platform.OS === 'ios' ? 'iPhone' : '브라우저';
