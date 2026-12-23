// 기사 위치: 기사 N명이 3초마다 위치 전송. 기사 API가 아직 없어 DRIVER_API(예: /api/drivers/location)를 줄 때만 돈다.
import http from 'k6/http';
import { check } from 'k6';
import { BASE } from './common.js';

export function drivers() {
  const res = http.post(`${BASE}${__ENV.DRIVER_API}`, JSON.stringify({
    driver_id: `d${__VU}`, lat: 37.5148 + (Math.random() - 0.5) * 0.05, lng: 127.0736 + (Math.random() - 0.5) * 0.05,
  }), { headers: { 'Content-Type': 'application/json' } });
  check(res, { '위치 2xx': (r) => r.status >= 200 && r.status < 300 });
}
