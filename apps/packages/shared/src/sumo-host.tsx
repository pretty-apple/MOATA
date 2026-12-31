import { reloadAppAsync } from 'expo';
import * as SecureStore from 'expo-secure-store';
import { useState } from 'react';
import { Platform } from 'react-native';

import { Button, Field } from './ui';

const HOST = 'moata-sumo-host';
export const sumoHost = process.env.EXPO_PUBLIC_SUMO === '1' && Platform.OS === 'android'
  ? SecureStore.getItem(HOST) || process.env.EXPO_PUBLIC_API_URL?.split('/')[2]?.split(':')[0] || '10.0.2.2'
  : '';

function isPrivate(host: string) {
  const octets = host.split('.');
  if (octets.length !== 4 || octets.some(v => !/^\d{1,3}$/.test(v) || String(Number(v)) !== v || Number(v) > 255)) return false;
  const [a, b] = octets.map(Number);
  return a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168);
}

export function SumoHost() {
  const [host, setHost] = useState(sumoHost);
  if (!sumoHost) return null;
  const apply = async () => {
    if (!isPrivate(host)) return;
    await SecureStore.setItemAsync(HOST, host);
    await reloadAppAsync('SUMO host');
  };
  return <Field value={host} label="잠실 SUMO · Mac Wi-Fi 주소" keyboardType="decimal-pad" autoComplete="off" onChangeText={setHost}
    hint={host === sumoHost ? '연습 계정만 사용하세요.' : '사설 IPv4 주소를 입력하고 적용하세요.'}
    right={<Button title="적용" kind="soft" small disabled={!isPrivate(host) || host === sumoHost} onPress={() => void apply()} />} />;
}
