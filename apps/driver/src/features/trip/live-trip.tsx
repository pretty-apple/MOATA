import { Button, color, Failure, Note, Screen, useIdempotencyKey } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useEffect, useRef, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { api } from '../auth/api';
import { isSumo, useTaxi } from '../location/sumo';
import { useDuty } from '../shift/provider';
import { alight, arrive, complete, interrupt, passVia, start } from './api';
import { InterruptScreen } from './interrupt-screen';
import { currentStop, dropoffs, nextParty, pickupKey, screenOf, viewOf, type Party, type Trip } from './rules';
import { ArriveScreen, BoardScreen, DepartScreen, DropScreen, EmptyScreen, FinishScreen } from './screens';
import { useGuidance } from './use-guidance';
import { useTrip } from './use-trip';

const LEAVE_MS = 2500;
const ENDED: Partial<Record<Trip['status'], string>> = { COMPLETED: '운행을 마쳤어요', INTERRUPTED: '중단된 운행이에요', CANCELED: '취소된 운행이에요' };

export function LiveTrip({ tripId, onLeave }: { tripId: string; onLeave: () => void }) {
  const live = useTrip(tripId);
  const { current } = useDuty().state;
  const assigned = current?.trip as { trip_id: string; proposal_id?: string } | null | undefined;
  const proposalId = assigned?.trip_id === tripId ? assigned.proposal_id : undefined;
  const last = useRef(proposalId);
  useEffect(() => {
    if (!proposalId || proposalId === last.current) return;
    if (last.current) live.reread(current?.state_version ?? 0);
    last.current = proposalId;
  }, [proposalId]);
  if (live.trip) return <Steps key={pickupKey(live.trip)} {...live} trip={live.trip} onLeave={onLeave} />;
  return <Unready error={live.loadError} onLoad={live.load} onLeave={onLeave} />;
}

function Unready({ error, onLoad, onLeave }: { error: string; onLoad: () => void; onLeave: () => void }) {
  return (
    <Screen label="배차" title="운행 정보" onBack={onLeave}>
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="다시 시도" onPress={onLoad} />
        </>
      ) : <ActivityIndicator color={color.primary} accessibilityLabel="운행 정보를 불러오는 중" />}
    </Screen>
  );
}

type Live = Omit<ReturnType<typeof useTrip>, 'trip'> & { trip: Trip; onLeave: () => void };

function Steps({ trip, active, load, loadError, save, busy, error, onLeave }: Live) {
  const router = useRouter();
  const alightKey = useIdempotencyKey();
  const completeKey = useIdempotencyKey();
  const interruptKey = useIdempotencyKey();
  const [interrupting, setInterrupting] = useState(false);
  const guidance = useGuidance(trip, active);
  const taxi = useTaxi();
  const screen = screenOf(trip);
  const stop = currentStop(trip);
  const party = nextParty(trip);

  const waiting = isSumo && (screen === 'ARRIVE' || screen === 'DROP') &&
    (!taxi?.stopped || taxi.leg !== (screen === 'ARRIVE' ? 0 : dropoffs(trip).indexOf(stop!) + 1));
  const common = { trip, busy: busy || waiting, error: error || (waiting ? 'SUMO 차량이 도착하면 확인할 수 있어요.' : ''), onLeave };

  const openParty = ({ callId, members }: Party) => {
    if (isSumo) {
      if (busy || members.every(p => p.status === 'BOARDED')) return;
      const ids = members.map(p => p.participant_id);
      return save({ type: 'board', ids }, () => api.request('POST', `/driver/sumo/calls/${callId}/boarding`, {
        body: { trip_id: trip.trip_id, participant_ids: ids },
      }));
    }
    router.push({ pathname: '/calls/[callId]', params: { callId, tripId: trip.trip_id, participantIds: members.map((p) => p.participant_id).join(',') } });
  };

  if (screen === 'ARRIVE') return <ArriveScreen {...common} guidance={guidance} onArrive={(position) => save({ type: 'arrive' }, () => arrive(trip, position))} />;
  if (screen === 'BOARD') return <BoardScreen {...common} onOpen={openParty} />;
  if (screen === 'EMPTY') return <EmptyScreen {...common} />;
  if (screen === 'DEPART') return <DepartScreen {...common} guidance={guidance} onStart={() => save({ type: 'start' }, () => start(trip))} />;
  if (screen === 'DROP' && stop && party) {
    return (
      <>
        <DropScreen
          {...common} stop={stop} party={party} guidance={guidance} onInterrupt={() => setInterrupting(true)}
          onVia={() => save({ type: 'via' }, () => passVia(trip))}
          onAlight={(at, who, meter) => save({ type: 'alight', ids: who.members.map((p) => p.participant_id) }, () => alight(trip, at, who, meter, alightKey))}
        />
        {viewOf(trip, interrupting) === 'INTERRUPT' ? (
          <InterruptScreen
            trip={trip} active={active} position={guidance.position} busy={busy} error={error} onClose={() => setInterrupting(false)}
            onSend={(what) => save({ type: 'interrupt' }, () => interrupt(trip, what, interruptKey))}
          />
        ) : null}
      </>
    );
  }
  if (screen === 'MISSING') return <Unready error={loadError || '하차지 정보를 찾지 못했어요.'} onLoad={load} onLeave={onLeave} />;
  if (screen === 'FINISH') return <FinishScreen {...common} onComplete={() => save({ type: 'complete' }, () => complete(trip, completeKey))} />;
  return <Ended title={ENDED[trip.status] ?? ''} active={active} />;
}

function Ended({ title, active }: { title: string; active: boolean }) {
  const router = useRouter();
  const { duty } = useDuty();
  const goHome = () => router.replace('/');
  useEffect(() => void duty.load(), [duty]);
  useEffect(() => {
    if (!active) return;
    const timer = setTimeout(goHome, LEAVE_MS);
    return () => clearTimeout(timer);
  }, [active]);
  return (
    <Screen label="배차" footer={<Button title="홈으로" onPress={goHome} />}>
      <Note title={title}>잠시 뒤 홈으로 돌아가요.</Note>
    </Screen>
  );
}
