import { useLocalSearchParams, useRouter } from 'expo-router';

import { DemoTrip } from '../../features/navigation/demo-trip';
import { LiveTrip } from '../../features/trip/live-trip';

export default function TripScreen() {
  const router = useRouter();
  const { id } = useLocalSearchParams<{ id: string }>();
  const leave = () => (router.canGoBack() ? router.back() : router.replace('/'));
  return id === 'demo' ? <DemoTrip onLeave={leave} /> : <LiveTrip key={id} tripId={id} onLeave={leave} />;
}
