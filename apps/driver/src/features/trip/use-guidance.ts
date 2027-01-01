import { ApiError } from '@moata/shared';
import { activateKeepAwakeAsync, deactivateKeepAwake } from 'expo-keep-awake';
import { useEffect, useReducer, useState } from 'react';

import { useGps } from '../navigation/gps';
import type { Places, Position } from '../navigation/guide';
import { createRerouter } from '../navigation/reroute';
import { useVoice } from '../navigation/voice';
import { readRoute } from './api';
import { guidanceReducer, guideTo, needsRoute, type Directions } from './guidance';
import { createKeepAwake } from './keep-awake';
import { createNews, noticeOf, type News } from './news';
import { goalsOf, nextGoal, screenOf, type Trip } from './rules';

const RETRY_MS = 5000;
const NO_ROUTE = '경로를 찾지 못했어요. 다시 찾고 있어요.';
const AWAKE_TAG = 'moata-trip-guidance';
const keepAwake = createKeepAwake(() => activateKeepAwakeAsync(AWAKE_TAG), () => deactivateKeepAwake(AWAKE_TAG));

const placesOf = (trip: Trip): Places => Object.fromEntries(trip.stops.map((stop) => [stop.stop_id, stop.name]));

type ReadRoute = (position: Position) => Promise<Directions>;

export function useGuidance(trip: Trip, active: boolean, read: ReadRoute = (position) => readRoute(trip.trip_id, position)) {
  const { outdated = false, moved } = trip;
  const moves = moved?.count ?? 0;
  const goal = nextGoal(trip);
  const goals = goalsOf(trip);
  const on = active && goal !== null;
  const [kept, dispatch] = useReducer(guidanceReducer, null);
  const state = outdated ? null : goal ? guideTo(kept, goal, moves) : kept;
  const [position, setPosition] = useState<Position | null>(null);
  const [routeProblem, setRouteProblem] = useState('');
  const [attempt, setAttempt] = useState(0);
  const viaPassed = trip.via?.is_passed ?? false;
  const [routedPassed, setRoutedPassed] = useState(viaPassed); // 경유지를 지나면 경로를 새로 받는다
  const [begun, setBegun] = useState(false);
  const [, tick] = useReducer((count: number) => count + 1, 0);
  const screen = screenOf(trip);
  const guiding = screen === 'DROP' || (begun && screen === 'ARRIVE');

  const gps = useGps(on, (next) => {
    setPosition(next);
    dispatch({ type: 'move', position: next, now: Date.now() });
  });
  useEffect(() => {
    if (!on) return;
    dispatch({ type: 'restart', gps: true });
    const timer = setInterval(tick, 1000);
    return () => {
      clearInterval(timer);
      setPosition(null);
    };
  }, [on]);

  useEffect(() => {
    if (!on) return;
    keepAwake(true);
    return () => keepAwake(false);
  }, [on]);

  useEffect(() => {
    if (goal) dispatch({ type: 'goal', goal });
  }, [goal]);

  useEffect(() => {
    if (outdated) dispatch({ type: 'pause' });
  }, [outdated, position]);

  const [news, setNews] = useState<News | null>(null);
  const [teller] = useState(() => createNews(moves, setNews));
  useEffect(() => {
    if (on && !outdated && teller.update(moved)) setRouteProblem(NO_ROUTE);
  }, [on, outdated, moves]);
  useEffect(() => teller.stop, []);

  const waiting = on && !outdated && position !== null && (needsRoute(state, goals) || viaPassed !== routedPassed);
  useEffect(() => {
    if (!waiting) return;
    let ended = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    read(position!).then((route) => {
      if (ended) return;
      const action = { type: 'route' as const, route, goal: goal!, places: placesOf(trip), position: position!, moves };
      const matches = !needsRoute(guidanceReducer(null, action), goals);
      if (matches) {
        setRouteProblem('');
        setRoutedPassed(viaPassed);
      } else timer = setTimeout(() => setAttempt((n) => n + 1), RETRY_MS);
      if (matches || !state) dispatch(action);
    }).catch((e) => {
      if (ended) return;
      if (!(e instanceof ApiError)) console.error(e);
      setRouteProblem(NO_ROUTE);
      timer = setTimeout(() => setAttempt((n) => n + 1), RETRY_MS);
    });
    return () => {
      ended = true;
      clearTimeout(timer);
    };
  }, [waiting, goals.join(), attempt, viaPassed, moves]);

  const [rerouter] = useState(() => createRerouter<Directions>({ request: ({ position }) => read(position!), dispatch }));
  useEffect(() => {
    if (state && on) rerouter.update(state);
    else rerouter.stop();
  }, [state, on]);
  useEffect(() => () => rerouter.stop(), []);

  useVoice(guiding && on && state ? state.say : null, on && !outdated, news);

  const begin = () => {
    dispatch({ type: 'begin' });
    setBegun(true);
  };
  return { state, position, gps, guiding, begin, routeProblem: noticeOf(outdated, news, waiting ? routeProblem : '') };
}
