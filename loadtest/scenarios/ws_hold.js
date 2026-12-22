// 연결 유지: WebSocket만 대량으로 열고 붙잡는다 (realtime 연결 한도 측정)
import { check } from 'k6';
import { WebSocket } from 'k6/websockets';
import { setInterval } from 'k6/timers';
import { WS_URL } from './common.js';

export function hold(tokens) {
  const ws = new WebSocket(WS_URL);
  ws.onopen = () => {
    ws.send(tokens.holder); // 첫 메시지 = 토큰. 신청을 하지 않는 승객이라 조 이벤트가 오지 않는다
    check(true, { 'WebSocket 연결': (ok) => ok });
    setInterval(() => ws.send('ping'), 30000); // ALB 유휴 300초 안에 계속 보낸다
  };
  ws.onerror = (e) => check(false, { 'WebSocket 연결': (ok) => ok }) || console.error(`hold ws: ${e.error}`);
}
