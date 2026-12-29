import { Button, Failure, Note, useLive, useStream } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { Redirect, useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useEffect, useMemo, useState, useSyncExternalStore } from 'react';
import { ActivityIndicator } from 'react-native';

import { api, useSession } from '../../../features/auth/api';
import { EmergencyScreen, ReportScreen } from '../../../features/riding/help-screens';
import { createReport, reportText, type Report } from '../../../features/riding/help';
import { Page } from '../../../features/riding/parts';
import { canReport, createRide, watchOf } from '../../../features/riding/ride';
import { BoardingScreen, OverScreen, RidingScreen } from '../../../features/riding/screens';
import { createShare } from '../../../features/riding/share';
import { ShareScreen } from '../../../features/riding/share-screen';
import { shelf } from '../../../features/riding/shelf';

type Panel = 'boarding' | 'share' | 'emergency' | 'report' | null;

const now = () => api.clock.now() ?? Date.now();

export default function RidePage() {
  const { callId } = useLocalSearchParams<{ callId: string }>();
  const { session } = useSession();
  return <Riding key={`${session}/${callId}`} callId={callId} session={session} />;
}

function Riding({ callId, session }: { callId: string; session: number }) {
  const router = useRouter();
  const { store, share, report } = useMemo(() => {
    const request = api.inSession(session);
    const ride = createRide({ request, callId });
    const getMe = () => (ride.isOpen() && api.getSession() === session && ride.get().view.stage !== 'OVER' ? ride.get().me : null);
    return { store: ride, share: createShare({ request, shelf, getMe, now }), report: createReport({ request, callId, newKey: randomUUID }) };
  }, [callId, session]);
  const state = useSyncExternalStore(store.subscribe, store.get, store.get);
  const { record } = useSyncExternalStore(share.subscribe, share.get, share.get);
  const { view, me, error } = state;
  const [isFocused, setFocused] = useState(true);
  const [panel, setPanel] = useState<Panel>(null);
  const [text, setText] = useState('');
  const [reported, setReported] = useState<Report | null>(null);
  const watch = watchOf(view);
  useLive(store, api.clock, isFocused ? watch : { every: null, deadline: null });
  useStream('customer', api, store.onEvent);
  useFocusEffect(
    useCallback(() => {
      setFocused(true);
      if (store.isOpen()) void store.refresh();
      return () => setFocused(false);
    }, [store]),
  );
  useEffect(() => {
    if (view.stage === 'OVER') {
      if (view.tripId) void share.forget({ call_id: callId, trip_id: view.tripId, ...(me?.trip_id === view.tripId ? { participant_id: me.participant_id } : {}) });
    } else void share.load();
  }, [state]);

  const goHome = useCallback(() => router.dismissTo('/'), [router]);
  const close = useCallback(() => setPanel(null), []);
  const ride = 'ride' in view ? view.ride : null;

  if (panel === 'emergency') return <EmergencyScreen callId={callId} session={session} plate={ride?.vehicle.plate_number ?? null} onBack={close} />;
  if (view.stage === 'PICKUP') return <Redirect href={{ pathname: '/calls/[callId]/pickup', params: { callId } }} />;
  if (view.stage === 'CALL') return <Redirect href={{ pathname: '/calls/[callId]', params: { callId } }} />;

  const failure = error ? (
    <>
      <Failure>{error}</Failure>
      <Button kind="soft" title="다시 확인" onPress={() => void store.load()} />
    </>
  ) : null;
  const result = reported && reportText(reported);
  const receipt = result ? <Note title={result.title}>{result.note}</Note> : null;
  const reporting = receipt ?? (canReport(view) ? <Button kind="soft" title="타지 않았어요" onPress={() => setPanel('report')} /> : null);

  if (view.stage === 'OVER') return <OverScreen view={view} report={receipt} onBack={goHome} />;
  if (!ride)
    return (
      <Page title="탑승 확인" onBack={goHome}>
        {view.stage === 'CHECKING' ? <Note title="확인하고 있어요">운행 상태가 확인되면 바로 보여 드릴게요.</Note> : null}
        {failure ?? <ActivityIndicator accessibilityLabel="운행 상태를 확인하는 중" />}
      </Page>
    );
  if (panel === 'report' && canReport(view) && !reported)
    return <ReportScreen text={text} onText={setText} onBack={close} onSend={async () => { const done = await report(text); setReported(done); return done; }} />;
  if (view.stage === 'RIDING' && panel === 'share')
    return <ShareScreen share={share} record={record} vehicle={ride.vehicle} onBack={close} onEmergency={() => setPanel('emergency')} />;
  if (view.stage === 'BOARDING' || panel === 'boarding')
    return <BoardingScreen ride={ride} failure={failure} report={reporting} onBack={view.stage === 'BOARDING' ? goHome : close} />;
  return (
    <RidingScreen
      ride={ride} now={now()} failure={failure} report={reporting} onBack={goHome}
      onBoarding={() => setPanel('boarding')} onShare={() => setPanel('share')} onEmergency={() => setPanel('emergency')}
    />
  );
}
