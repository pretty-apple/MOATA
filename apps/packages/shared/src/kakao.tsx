import { useEffect, useRef, useState } from 'react';
import { ActivityIndicator, Platform } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import { WebView } from 'react-native-webview';

import { ApiError, type Api, type Tokens } from './api';
import { useTask } from './hooks';
import { color } from './theme';
import { Button, Failure, Screen } from './ui';

export type KakaoFound<Prefill> = { result: 'LINK_REQUIRED' | 'SIGNUP_REQUIRED'; session: null; kakao_ticket: string; prefill: Prefill };
type KakaoResult<Prefill> = KakaoFound<Prefill> | { result: 'LOGGED_IN'; session: Tokens };

type Props<Prefill> = { api: Api; app: 'customer' | 'driver'; onFound: (found: KakaoFound<Prefill>) => void; onBack: () => void };
type Start = { authorize_url: string; state: string; redirect_uri: string };

const STATE = 'kakao-state';

export function KakaoLogin<Prefill>({ api, app, onFound, onBack }: Props<Prefill>) {
  const { error, run } = useTask();
  const [start, setStart] = useState<Start | null>(null);
  const answered = useRef(false);
  const gone = useRef(false);

  const begin = () =>
    run(async () => {
      answered.current = false;
      const next = await api.request<Start>('GET', `/${app}/auth/kakao/start`, { auth: false });
      if (Platform.OS !== 'web') return setStart(next);
      sessionStorage.setItem(STATE, next.state);
      window.location.assign(next.authorize_url);
    });
  useEffect(() => {
    gone.current = false;
    const query = Platform.OS === 'web' ? window.location.search.slice(1) : '';
    const state = new URLSearchParams(query).get('state');
    if (!state) begin();
    else if (state === sessionStorage.getItem(STATE)) finish(query);
    else fail();
    return () => void (gone.current = true);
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
      const data = await api.request<KakaoResult<Prefill>>('GET', `/${app}/auth/kakao/callback?${query}`, { auth: false });
      if (gone.current) return;
      if (data.session) {
        onBack();
        return api.setTokens(data.session);
      }
      onFound(data);
    });

  if (!start)
    return (
      <Screen label="카카오 로그인" title="카카오로 시작하기" onBack={onBack} footer={error ? <Button title="다시 시도" onPress={begin} /> : null}>
        {error ? <Failure>{error}</Failure> : <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />}
      </Screen>
    );
  return (
    <SafeAreaView style={{ flex: 1, backgroundColor: color.white }}>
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
