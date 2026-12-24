import { Theme } from '@moata/shared';
import { Stack } from 'expo-router';
import { StatusBar } from 'expo-status-bar';

import { useSession } from '../features/auth/api';

const GREEN = { primary: '#007d70', tint: '#e5f7f1', field: '#f3f6fa', fieldLine: '#f3f6fa' };

export default function Layout() {
  const { ready, tokens } = useSession();
  if (!ready) return null;
  return (
    <Theme.Provider value={GREEN}>
      <StatusBar style="dark" />
      <Stack screenOptions={{ headerShown: false, title: '모아타 기사' }}>
        <Stack.Screen name="index" />
        <Stack.Protected guard={!!tokens}>
          <Stack.Screen name="calls/[callId]" />
        </Stack.Protected>
        <Stack.Protected guard={!tokens}>
          <Stack.Screen name="signup" />
        </Stack.Protected>
      </Stack>
    </Theme.Provider>
  );
}
