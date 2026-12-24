import { addNaverMapAuthFailureListener, NaverMapView } from '@mj-studio/react-native-naver-map';
import { Failure } from '@moata/shared';
import { useEffect, useState } from 'react';
import { StyleSheet, View } from 'react-native';

const REASONS: Record<string, string> = {
  800: '앱에 지도 키가 없어요. apps/driver/.env.local에 NAVER_MAPS_CLIENT_ID를 적고, apps/driver에서 npx expo prebuild --clean을 실행한 뒤 앱을 다시 빌드해 주세요.',
  401: '지도 키가 틀렸거나 네이버 콘솔에 앱 ID(com.moata.driver)가 등록되지 않았어요.',
  429: '네이버 콘솔에서 Dynamic Map이 꺼져 있거나 사용량을 넘었어요.',
};

type Props = { center: { latitude: number; longitude: number } };

export function NavigationMap({ center }: Props) {
  const [listening, setListening] = useState(false);
  const [error, setError] = useState<string>();
  useEffect(() => {
    const subscription = addNaverMapAuthFailureListener(({ code, message }) =>
      setError(`${REASONS[code] ?? message} (${code})`));
    setListening(true);
    return () => subscription.remove();
  }, []);
  if (error) return <View style={styles.failure}><Failure>{error}</Failure></View>;
  if (!listening) return null;
  return <NaverMapView style={styles.map} initialCamera={{ ...center, zoom: 15 }} />;
}

const styles = StyleSheet.create({
  map: { flex: 1 },
  failure: { flex: 1, justifyContent: 'center', padding: 24 },
});
