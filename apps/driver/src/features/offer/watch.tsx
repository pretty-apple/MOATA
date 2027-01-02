import { useStream } from '@moata/shared';
import { keepFresh } from '@moata/shared/src/deadline';
import { randomUUID } from 'expo-crypto';
import { useRouter } from 'expo-router';
import { useEffect, useSyncExternalStore } from 'react';
import { AppState } from 'react-native';

import { api, useSession } from '../auth/api';
import type { Duty } from '../shift/duty';
import { useDuty } from '../shift/provider';
import { changeOf, createChange, watchOf as watchChange, type ChangeStore } from './change';
import { createOffer, currentOf, requestOf, watchOf, type Offer } from './offer';

const RECHECK_MS = 1000;
const offers = new WeakMap<Duty, Offer>();
const changes = new WeakMap<Duty, ChangeStore>();
const linksOf = (duty: Duty) =>
  ({ duty, request: api.inSession(api.getSession()), now: api.clock.now, newKey: randomUUID, wait: () => new Promise<void>((resolve) => setTimeout(resolve, RECHECK_MS)) });

/** 근무마다 하나를 함께 쓴다. 근무는 로그인할 때마다 새로 만들어지므로 요청과 키도 함께 사라진다. */
function offerOf(duty: Duty): Offer {
  const made = offers.get(duty);
  if (made) return made;
  const offer = createOffer({ ...linksOf(duty), judge: changeStoreOf(duty).judge });
  offers.set(duty, offer);
  return offer;
}

function changeStoreOf(duty: Duty): ChangeStore {
  const made = changes.get(duty);
  if (made) return made;
  const change = createChange(linksOf(duty));
  changes.set(duty, change);
  return change;
}

export function useChange() {
  const { duty } = useDuty();
  const change = changeStoreOf(duty);
  return { change, ...useSyncExternalStore(change.subscribe, change.get, change.get) };
}

export function useOffer() {
  const { duty, state } = useDuty();
  const offer = offerOf(duty);
  return { offer, me: state.me, current: currentOf(duty), error: state.error, ...useSyncExternalStore(offer.subscribe, offer.get, offer.get) };
}

/** 로그인한 동안 요청을 지켜보고, 새 요청이나 승차장 변경안이 오면 응답 화면을 연다. */
export function OfferWatch() {
  const { tokens, session } = useSession();
  return tokens ? <Watch key={session} /> : null;
}

function Watch() {
  const router = useRouter();
  const { duty } = useDuty();
  const { offer, current } = useOffer();
  const { change: store, end } = useChange();
  const change = changeOf(current);
  const [ofChange, ofOffer] = [watchChange(current, end), watchOf(current)];
  const [every, deadline] = [ofChange.every ?? ofOffer.every, ofChange.deadline ?? ofOffer.deadline];
  const request = requestOf(current);
  useStream('driver', api, (event) => {
    store.judge.onEvent(event);
    offer.onEvent(event);
  });
  useEffect(() => keepFresh({ clock: api.clock, every, deadline, load: () => void (AppState.currentState !== 'background' && store.poll()) }), [store, every, deadline]);
  useEffect(() => {
    if (request) router.navigate({ pathname: '/offer/[id]', params: { id: request.proposal_id } });
  }, [request?.proposal_id, request?.version, request?.attempt_no]);
  useEffect(() => {
    if (change && change.decision === null) router.navigate('/pickup-change');
  }, [change?.proposal_id, change?.version, change?.attempt_no]);
  return null;
}
