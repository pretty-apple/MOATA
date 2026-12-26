import { Redirect } from 'expo-router';

import { NavigationMap } from '../features/navigation/map';

const LINE = [{ lat: 37.5154, lng: 127.0731 }, { lat: 37.5164, lng: 127.0731 }];

export default function DevMap() {
  if (!__DEV__) return <Redirect href="/" />;
  return <NavigationMap line={LINE} stops={[]} car={{ ...LINE[0], heading: 0 }} follow moveMs={0} />;
}
