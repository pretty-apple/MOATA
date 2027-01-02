import { usePushTap, usePushToken } from '@moata/shared';
import { Stack, usePathname, useRouter } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import { useEffect } from 'react';

import { api, useSession } from '../features/auth/api';
import { LoginToast } from '../features/auth/login-toast';
import { SignupProvider } from '../features/auth/signup';
import { claimFirstOpen } from '../features/call-recovery/screen';
import { pathOf, pendingPath } from '../features/entry/entry';

export default function Layout() {
  const router = useRouter();
  const pathname = usePathname();
  const { ready, tokens, session } = useSession();
  const loggedIn = !!tokens;
  usePushToken('customer', api, loggedIn);
  usePushTap(ready, (target, noticeId) => {
    if (noticeId) void api.request('PATCH', `/customer/me/notifications/${encodeURIComponent(noticeId)}`, { body: { is_read: true } }).catch(() => {});
    router.push(pathOf(target) ?? '/me/notifications');
  });
  useEffect(() => {
    const path = pendingPath();
    if (loggedIn && path) router.replace(path);
  }, [loggedIn]);
  // 다른 화면을 먼저 본 사람이 홈으로 가면 진행 중인 호출로 다시 보내지 않는다. 로그인 화면에서 넘어온 새 로그인은 막지 않게 주소가 바뀔 때만 본다
  useEffect(() => {
    if (pathname !== '/') claimFirstOpen(session);
  }, [pathname]);
  if (!ready) return null;
  return (
    <SignupProvider>
      <StatusBar style="dark" />
      <Stack screenOptions={{ headerShown: false, title: '모아타' }}>
        <Stack.Screen name="index" />
        <Stack.Screen name="invitations/[invitationId]" />
        <Stack.Screen name="calls/[callId]/index" />
        <Stack.Protected guard={loggedIn}>
          <Stack.Screen name="me/index" />
          <Stack.Screen name="me/notifications" />
          <Stack.Screen name="me/notification-settings" />
          <Stack.Screen name="me/pay" />
          <Stack.Screen name="me/reservations/index" />
          <Stack.Screen name="me/reservations/[reservationId]" />
          <Stack.Screen name="me/places" />
          <Stack.Screen name="me/benefits/index" />
          <Stack.Screen name="me/benefits/history" />
          <Stack.Screen name="me/trips/index" />
          <Stack.Screen name="me/trips/[tripId]" />
          <Stack.Screen name="me/trips/[tripId]/detail" />
          <Stack.Screen name="me/trips/[tripId]/lost-item" />
          <Stack.Screen name="me/support/index" />
          <Stack.Screen name="me/support/new" />
          <Stack.Screen name="me/support/[caseId]" />
          <Stack.Screen name="me/orders/[orderId]" />
          <Stack.Screen name="me/payments/[paymentId]/card" />
          <Stack.Screen name="me/payments/[paymentId]/correction" />
          <Stack.Screen name="me/payment-tasks/[taskId]" />
          <Stack.Screen name="me/phone" />
          <Stack.Screen name="me/withdraw" />
          <Stack.Screen name="calls/[callId]/pickup" />
          <Stack.Screen name="calls/[callId]/ride" options={{ gestureEnabled: false }} />
          <Stack.Screen name="calls/[callId]/matching" />
          <Stack.Screen name="calls/[callId]/benefits" />
          <Stack.Screen name="ride-request/index" />
          <Stack.Screen name="ride-request/conditions" />
          <Stack.Screen name="ride-request/party-route" />
          <Stack.Screen name="ride-request/confirm" />
        </Stack.Protected>
        <Stack.Protected guard={!loggedIn}>
          <Stack.Screen name="kakao" />
          <Stack.Screen name="link" />
          <Stack.Screen name="recover" />
          <Stack.Screen name="signup/index" />
          <Stack.Screen name="signup/profile" />
          <Stack.Screen name="signup/phone" />
          <Stack.Screen name="signup/done" options={{ gestureEnabled: false }} />
        </Stack.Protected>
      </Stack>
      <LoginToast />
    </SignupProvider>
  );
}
