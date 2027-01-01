import { Theme, usePushToken } from '@moata/shared';
import { reloadAppAsync } from 'expo';
import { Stack } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import { useContext, useEffect } from 'react';
import { Platform } from 'react-native';

import { api, useSession } from '../features/auth/api';
import { VoiceRequest } from '../features/boarding/voice-request';
import { OfferWatch } from '../features/offer/watch';
import { DutyProvider } from '../features/shift/provider';
import { ZoneWatch } from '../features/zones/watch';

let hasOpened = false;

export default function Layout() {
  useEffect(() => {
    const wasSpeechShutDown = Platform.OS === 'android' && hasOpened;
    hasOpened = true;
    if (wasSpeechShutDown) void reloadAppAsync();
  }, []);
  const theme = useContext(Theme);
  const { ready, tokens, session } = useSession();
  usePushToken('driver', api, !!tokens);
  if (!ready) return null;
  return (
    <Theme.Provider value={{ ...theme, badge: '기사' }}>
      <StatusBar style="dark" />
      <DutyProvider session={session} isLoggedIn={!!tokens}>
        <OfferWatch />
        <ZoneWatch />
        <Stack screenOptions={{ headerShown: false, title: '모아타 기사' }}>
          <Stack.Screen name="index" />
          <Stack.Protected guard={!!tokens}>
            <Stack.Screen name="alerts" />
            <Stack.Screen name="application" />
            <Stack.Screen name="calls/[callId]" />
            <Stack.Screen name="congestion" />
            <Stack.Screen name="found-items" />
            <Stack.Screen name="offer/[id]" />
            <Stack.Screen name="pickup-change" />
            <Stack.Screen name="history/index" />
            <Stack.Screen name="history/[tripId]" />
            <Stack.Screen name="me" />
            <Stack.Screen name="support/index" />
            <Stack.Screen name="support/[caseId]" />
            <Stack.Screen name="trip/[id]" />
            <Stack.Screen name="withdraw" />
            <Stack.Screen name="zone" />
          </Stack.Protected>
          <Stack.Protected guard={!tokens}>
            <Stack.Screen name="signup" />
            <Stack.Screen name="kakao" />
            <Stack.Screen name="password" />
          </Stack.Protected>
        </Stack>
      </DutyProvider>
      {tokens ? <VoiceRequest /> : null}
    </Theme.Provider>
  );
}
