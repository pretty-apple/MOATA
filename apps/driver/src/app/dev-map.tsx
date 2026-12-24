import { Redirect } from 'expo-router';

import { NavigationMap } from '../features/navigation/map';

export default function DevMap() {
  if (!__DEV__) return <Redirect href="/" />;
  return <NavigationMap center={{ latitude: 37.5154, longitude: 127.0731 }} />;
}
