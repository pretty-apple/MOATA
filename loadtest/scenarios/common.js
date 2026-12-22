import http from 'k6/http';

export const BASE = (__ENV.BASE_URL || 'http://localhost:8000').replace(/\/$/, '');
export const WS_URL = __ENV.WS_URL || `${BASE.replace(/^http/, 'ws')}/ws`;

// 러너마다 한 번: 가짜 로그인 토큰 (api에 LOADTEST_AUTH=1일 때만 열림). 접속 토큰은 30분짜리
export function setup() {
  const login = (sub, role) => {
    const res = http.post(`${BASE}/api/auth/loadtest`, JSON.stringify({ sub, role }), { headers: { 'Content-Type': 'application/json' } });
    if (res.status !== 200) throw new Error(`가짜 로그인 실패 ${res.status}: api의 LOADTEST_AUTH가 꺼져 있나요?`);
    return res.json('access_token');
  };
  // 붙잡아 둘 연결(holder)은 신청하는 승객(rider)과 다른 사람이어야 한다. 같으면 조 이벤트 하나가 모든 연결에 간다
  return { rider: login('k6-rider', 'passenger'), holder: login('k6-holder', 'passenger'), watcher: login('k6-watcher', 'loadtest') };
}
