import { Button, color, Failure, Screen } from '@moata/shared';
import { Redirect, useRouter } from 'expo-router';
import { useRef } from 'react';
import { ActivityIndicator } from 'react-native';

import { useApplication } from '../features/application/api';
import { ApplicationForm } from '../features/application/form';

export default function ApplicationScreen() {
  const router = useRouter();
  const { state, error, load } = useApplication();
  const first = useRef(state);
  first.current ??= state;
  if (!first.current)
    return (
      <Screen label="자격과 차량" title="자격과 차량" onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))} footer={error ? <Button title="다시 시도" onPress={load} /> : null}>
        {error ? <Failure>{error}</Failure> : <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />}
      </Screen>
    );
  if (first.current.application?.status === 'SUBMITTED') return <Redirect href="/" />;
  return <ApplicationForm {...first.current} onBack={() => (router.canGoBack() ? router.back() : router.replace('/'))} onSent={() => router.dismissTo('/')} />;
}
