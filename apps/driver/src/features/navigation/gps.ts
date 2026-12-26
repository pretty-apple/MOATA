import * as Location from 'expo-location';
import { useEffect, useRef, useState } from 'react';

import { toPosition, type Position } from './guide';

const DENIED = '휴대폰 설정에서 위치 사용을 허용해 주세요.';
const NOT_PRECISE = '휴대폰 설정에서 정확한 위치를 허용해 주세요.';
const TURNED_OFF = '휴대폰의 위치 기능을 켜 주세요.';
const NOT_FOUND = '지금 위치를 찾지 못했어요. 휴대폰의 위치 기능이 켜져 있는지 봐 주세요.';

export function useGps(on: boolean, onMove: (position: Position) => void) {
  const [problem, setProblem] = useState('');
  const [attempt, setAttempt] = useState(0);
  const asked = useRef(-1);

  useEffect(() => {
    if (!on) return;
    let ended = false;
    let stop = () => {};

    async function start() {
      let permission = await Location.getForegroundPermissionsAsync();
      if (!permission.granted && asked.current !== attempt && !ended) {
        asked.current = attempt;
        permission = await Location.requestForegroundPermissionsAsync();
      }
      if (ended) return;
      if (!permission.granted) return setProblem(DENIED);
      if (permission.android?.accuracy === 'coarse' || permission.ios?.accuracy === 'reduced') return setProblem(NOT_PRECISE);
      const turnedOn = await Location.hasServicesEnabledAsync();
      if (ended) return;
      if (!turnedOn) return setProblem(TURNED_OFF);
      setProblem('');
      const watch = await Location.watchPositionAsync(
        { accuracy: Location.Accuracy.BestForNavigation, timeInterval: 1000, distanceInterval: 0, mayShowUserSettingsDialog: false },
        (location) => {
          const position = toPosition(location);
          if (ended || !position) return;
          setProblem('');
          onMove(position);
        },
        () => ended || setProblem(NOT_FOUND),
      );
      stop = () => watch.remove();
      if (ended) stop();
    }

    start().catch(() => ended || setProblem(NOT_FOUND));
    return () => {
      ended = true;
      stop();
      setProblem('');
    };
  }, [on, attempt]);

  return { problem, retry: () => setAttempt((n) => n + 1) };
}
