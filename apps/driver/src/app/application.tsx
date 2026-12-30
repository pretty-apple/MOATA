import { Button, color, Failure, Screen } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useRef } from 'react';
import { ActivityIndicator } from 'react-native';

import { useApplication } from '../features/application/api';
import { ApplicationForm } from '../features/application/form';
import { ApplicationAction, ApplicationStatus, statusTitle } from '../features/application/status';

export default function ApplicationScreen() {
  const router = useRouter();
  const { state, error, load } = useApplication();
  const back = () => (router.canGoBack() ? router.back() : router.replace('/'));
  const first = useRef(state);
  first.current ??= state;
  if (!first.current)
    return (
      <Screen label="자격과 차량" title="자격과 차량" onBack={back} footer={error ? <Button title="다시 시도" onPress={load} /> : null}>
        {error ? <Failure>{error}</Failure> : <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />}
      </Screen>
    );
  if (first.current.application?.status === 'SUBMITTED') {
    const now = state?.application ? state : first.current;
    return (
      <Screen label="자격과 차량" title={statusTitle(now)} onBack={back} footer={<ApplicationAction status={now.application!.status} onRefresh={load} />}>
        <Failure>{error}</Failure>
        <ApplicationStatus {...now} />
      </Screen>
    );
  }
  return <ApplicationForm {...first.current} onBack={back} onSent={() => router.dismissTo('/')} />;
}
