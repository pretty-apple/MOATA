import { ApiError, Button, Failure, Screen, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useEffect, useRef, useState } from 'react';
import { ActivityIndicator, Platform } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import { WebView } from 'react-native-webview';

import { api, type KakaoResult } from '../features/auth/api';
import { birthInput } from '../features/auth/format';
import { useSignup } from '../features/auth/signup';

type Start = { authorize_url: string; state: string; redirect_uri: string };

const STATE = 'kakao-state';

export default function Kakao() {
  const router = useRouter();
  const { restart } = useSignup();
  const { error, run } = useTask();
  const [start, setStart] = useState<Start | null>(null);
  const answered = useRef(false);

  const begin = () =>
    run(async () => {
      answered.current = false;
      const next = await api.request<Start>('GET', '/customer/auth/kakao/start', { auth: false });
      if (Platform.OS !== 'web') return setStart(next);
      sessionStorage.setItem(STATE, next.state);
      window.location.assign(next.authorize_url);
    });
  useEffect(() => {
    const query = Platform.OS === 'web' ? window.location.search.slice(1) : '';
    const state = new URLSearchParams(query).get('state');
    if (!state) begin();
    else if (state === sessionStorage.getItem(STATE)) finish(query);
    else fail();
  }, []);

  const fail = () =>
    run(async () => {
      answered.current = true;
      setStart(null);
      throw new ApiError(0, 'KAKAO_UNAVAILABLE', '카카오 로그인을 다시 시작해 주세요.');
    });

  const finish = (query: string) =>
    run(async () => {
      setStart(null);
      const { result, session, kakao_ticket, prefill } = await api.request<KakaoResult>('GET', `/customer/auth/kakao/callback?${query}`, { auth: false });
      if (session) return api.setTokens(session);
      restart({ kakaoTicket: kakao_ticket, name: prefill?.name ?? '', gender: prefill?.gender ?? '', birth: birthInput(prefill?.birth_date ?? ''), phone: prefill?.phone ?? '' });
      router.replace(result === 'LINK_REQUIRED' ? '/link' : '/signup/profile');
    });

  if (!start)
    return (
      <Screen label="카카오 로그인" title="카카오로 시작하기" onBack={() => router.dismissTo('/')} footer={error ? <Button title="다시 시도" onPress={begin} /> : null}>
        {error ? <Failure>{error}</Failure> : <ActivityIndicator accessibilityLabel="불러오는 중" />}
      </Screen>
    );
  return (
    <SafeAreaView style={{ flex: 1, backgroundColor: '#ffffff' }}>
      <WebView
        source={{ uri: start.authorize_url }}
        onError={() => answered.current || fail()}
        onHttpError={({ nativeEvent }) => nativeEvent.statusCode < 500 || answered.current || fail()}
        incognito
        onShouldStartLoadWithRequest={({ url }) => {
          if (url.split('?')[0] !== start.redirect_uri) return true;
          if (!answered.current) {
            answered.current = true;
            const query = url.split('?')[1]?.split('#')[0] ?? '';
            if (query.split('&').includes(`state=${start.state}`)) finish(query);
            else fail();
          }
          return false;
        }}
      />
    </SafeAreaView>
  );
}
