// 승객 몰림: 잠실 공연장 앞에서 합승 신청 → WebSocket으로 제안 받기 → 확정 (services/loadtest.py와 같은 흐름)
import http from 'k6/http';
import { check } from 'k6';
import { WebSocket } from 'k6/websockets';
import { BASE, WS_URL } from './common.js';

const JAMSIL = [37.5148, 127.0736];
const DESTS = [[37.4979, 127.0276], [37.5446, 127.0557], [37.5145, 127.1059], [37.5665, 126.978], [37.4837, 127.0324], [37.54, 127.1238]];
const jitter = () => (Math.random() - 0.5) * 0.006;

export function riders(tokens) {
  const dest = DESTS[Math.floor(Math.random() * DESTS.length)];
  const res = http.post(`${BASE}/api/requests`, JSON.stringify({
    lat: JAMSIL[0] + jitter(), lng: JAMSIL[1] + jitter(), dest_lat: dest[0], dest_lng: dest[1],
  }), { headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${tokens.rider}` } });
  check(res, { '신청 201': (r) => r.status === 201 });
}

export function confirmer(tokens) {
  const ws = new WebSocket(WS_URL);
  ws.onopen = () => ws.send(tokens.watcher); // 첫 메시지 = 토큰. 부하 테스트 역할은 모든 조 이벤트를 받는다
  ws.onmessage = (e) => {
    const ev = JSON.parse(e.data);
    if (ev.type !== 'group.proposed') return;
    const res = http.post(`${BASE}/api/groups/${ev.group_id}/confirm`, null, { headers: { Authorization: `Bearer ${tokens.watcher}` } });
    check(res, { '확정 200·409·410': (r) => [200, 409, 410].includes(r.status) }); // 409 이미 확정, 410 확보 시간 지남
  };
  ws.onerror = (e) => console.error(`confirmer ws: ${e.error}`);
}
