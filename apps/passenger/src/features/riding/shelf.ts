import * as SecureStore from 'expo-secure-store';
import { Platform } from 'react-native';

import { createShelf, type Shared } from './share';

const KEY = 'moata-share';

export const shelf = createShelf({
  async read() {
    try {
      const saved = Platform.OS === 'web' ? sessionStorage.getItem(KEY) : await SecureStore.getItemAsync(KEY);
      return saved ? (JSON.parse(saved) as Shared) : null;
    } catch {
      return null;
    }
  },
  async write(record) {
    if (Platform.OS === 'web') {
      if (record) sessionStorage.setItem(KEY, JSON.stringify(record));
      else sessionStorage.removeItem(KEY);
    } else if (record) await SecureStore.setItemAsync(KEY, JSON.stringify(record));
    else await SecureStore.deleteItemAsync(KEY);
  },
});
