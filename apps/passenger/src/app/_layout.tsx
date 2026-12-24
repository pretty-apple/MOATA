import { usePushToken } from '@moata/shared';
import { Stack } from 'expo-router';
import { StatusBar } from 'expo-status-bar';

import { api, useSession } from '../features/auth/api';
import { SignupProvider } from '../features/auth/signup';

export default function Layout() {
  const { ready, tokens } = useSession();
  usePushToken('customer', api, !!tokens);
  if (!ready) return null;
  return (
    <SignupProvider>
      <StatusBar style="dark" />
      <Stack screenOptions={{ headerShown: false, title: '모아타' }}>
        <Stack.Screen name="index" />
        <Stack.Protected guard={!!tokens}>
          <Stack.Screen name="me/index" />
          <Stack.Screen name="me/notifications" />
          <Stack.Screen name="me/notification-settings" />
          <Stack.Screen name="me/phone" />
          <Stack.Screen name="me/withdraw" />
          <Stack.Screen name="calls/[callId]/pickup" />
        </Stack.Protected>
        <Stack.Protected guard={!tokens}>
          <Stack.Screen name="kakao" />
          <Stack.Screen name="link" />
          <Stack.Screen name="recover" />
          <Stack.Screen name="signup/index" />
          <Stack.Screen name="signup/profile" />
          <Stack.Screen name="signup/phone" />
          <Stack.Screen name="signup/done" options={{ gestureEnabled: false }} />
        </Stack.Protected>
      </Stack>
    </SignupProvider>
  );
}
