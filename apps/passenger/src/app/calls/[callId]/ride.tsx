import { Button, Failure, Note, useLive, useStream, color } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { Redirect, useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useEffect, useMemo, useState, useSyncExternalStore } from 'react';
import { ActivityIndicator, AppState } from 'react-native';

import { api, useSession } from '../../../features/auth/api';
import { EmergencyScreen, ReportScreen } from '../../../features/riding/help-screens';
import { createReport, reportText, type Report } from '../../../features/riding/help';
import { Page } from '../../../features/riding/parts';
import { canReport, confirmedMe, createRide, fareTripOf, tripOf, watchOf } from '../../../features/riding/ride';
import { createRoute, isRouteVisible } from '../../../features/riding/route';
import { BoardingScreen, OverScreen, RidingScreen, StopList } from '../../../features/riding/screens';
import { createShare } from '../../../features/riding/share';
import { ShareScreen } from '../../../features/riding/share-screen';
import { shelf } from '../../../features/riding/shelf';
import { createTakeover } from '../../../features/riding/takeover';
import { TakeoverNotice, TakeoverScreen } from '../../../features/riding/takeover-screen';

type Panel = 'boarding' | 'share' | 'emergency' | 'report' | null;

const now = () => api.clock.now() ?? Date.now();

export default function RidePage() {
  const { callId } = useLocalSearchParams<{ callId: string }>();
  const { session } = useSession();
  return <Riding key={`${session}/${callId}`} callId={callId} session={session} />;
}

function Riding({ callId, session }: { callId: string; session: number }) {
  const router = useRouter();
  const { store, route, share, report, takeover } = useMemo(() => {
    const request = api.inSession(session);
    const ride = createRide({ request, callId });
    const getMe = () => (ride.isOpen() && api.getSession() === session ? confirmedMe(ride.get()) : null);
    const drive = createRoute({
      request, recheck: ride.sync, tick: api.clock.tick,
      getTripId: () => (ride.isOpen() && api.getSession() === session ? tripOf(ride.get()) : null),
    });
    const handover = createTakeover({
      request, callId, newKey: randomUUID, recheck: ride.load, tick: api.clock.tick,
      getView: () => (ride.isOpen() && api.getSession() === session ? ride.get().view : null),
    });
    return { store: ride, route: drive, share: createShare({ request, shelf, getMe, now }), report: createReport({ request, callId, newKey: randomUUID }), takeover: handover };
  }, [callId, session]);
  const state = useSyncExternalStore(store.subscribe, store.get, store.get);
  const drive = useSyncExternalStore(route.subscribe, route.get, route.get);
  const offer = useSyncExternalStore(takeover.subscribe, takeover.get, takeover.get);
  const { record } = useSyncExternalStore(share.subscribe, share.get, share.get);
  const { view, me, error } = state;
  const [isFocused, setFocused] = useState(false);
  const [appState, setAppState] = useState(AppState.currentState);
  const [panel, setPanel] = useState<Panel>(null);
  const [text, setText] = useState('');
  const [reported, setReported] = useState<Report | null>(null);
  const watch = watchOf(view);
  useLive(store, api.clock, isFocused ? watch : { every: null, deadline: null });
  useStream('customer', api, store.onEvent);
  useEffect(() => {
    const change = AppState.addEventListener('change', setAppState);
    setAppState(AppState.currentState);
    return () => change.remove();
  }, []);
  useEffect(() => {
    route.follow();
    return store.subscribe(route.follow);
  }, [store, route]);
  useEffect(() => {
    route.show(isRouteVisible(isFocused, appState, panel === 'boarding' ? null : panel));
    return () => route.show(false);
  }, [route, isFocused, appState, panel]);
  useEffect(() => {
    takeover.follow();
    return store.subscribe(takeover.follow);
  }, [store, takeover]);
  useEffect(() => {
    takeover.show(isRouteVisible(isFocused, appState, panel));
    return () => takeover.show(false);
  }, [takeover, isFocused, appState, panel]);
  useFocusEffect(
    useCallback(() => {
      setFocused(true);
      if (store.isOpen()) void store.refresh();
      return () => setFocused(false);
    }, [store]),
  );
  useEffect(() => {
    if (view.stage === 'OVER') {
      void share.forget(me?.trip_id === view.tripId ? me : null);
    } else void share.load();
  }, [state]);

  const fareTrip = fareTripOf(view);
  const canMove = isRouteVisible(isFocused, appState, panel === 'emergency' ? panel : null);
  useEffect(() => {
    if (fareTrip && canMove) router.replace({ pathname: '/me/trips/[tripId]', params: { tripId: fareTrip } });
  }, [router, fareTrip, canMove]);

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
        {failure ?? <ActivityIndicator color={color.primary} accessibilityLabel="운행 상태를 확인하는 중" />}
      </Page>
    );
  if (panel === 'report' && canReport(view) && !reported)
    return <ReportScreen text={text} onText={setText} onBack={close} onSend={async () => { const done = await report(text); setReported(done); return done; }} />;
  if (view.stage === 'RIDING' && panel === 'share')
    return <ShareScreen share={share} record={record} vehicle={ride.vehicle} onBack={close} onEmergency={() => setPanel('emergency')} />;
  const { confirm, isChanged, isBusy } = offer;
  if (view.stage === 'BOARDING' && confirm)
    return <TakeoverScreen confirm={confirm} isChanged={isChanged} isBusy={isBusy} onSend={() => void takeover.send(confirm)} onBack={takeover.close} />;
  const notice = <TakeoverNotice state={offer} onOpen={takeover.open} onRetry={() => void takeover.retry()} onReload={takeover.reload} />;
  if (view.stage === 'BOARDING' || panel === 'boarding')
    return <BoardingScreen ride={ride} failure={failure} takeover={notice} stops={view.stage === 'RIDING' ? <StopList ride={ride} drive={drive} now={now()} /> : null} report={reporting} onBack={view.stage === 'BOARDING' ? goHome : close} />;
  return (
    <RidingScreen
      ride={ride} drive={drive} now={now()} failure={failure} report={receipt} onBack={goHome}
      onBoarding={() => setPanel('boarding')} onShare={() => setPanel('share')} onEmergency={() => setPanel('emergency')}
    />
  );
}
