// 진입점: 환경 변수로 켠 시나리오만 돈다. 단계별 값은 runs/stage-*.yaml.
//   RIDER_RATE   초당 합승 신청 (0이면 끔)        DURATION  유지 시간 (기본 10m)
//   WS_VUS       유지할 WebSocket 연결 수 (0이면 끔)  WS_RAMP   연결을 늘리는 시간 (기본 5m)
//   DRIVER_RATE  초당 기사 위치 (DRIVER_API가 있을 때만)
// k6-operator가 parallelism만큼 러너를 띄우면 RIDER_RATE·WS_VUS는 러너끼리 나눠 맡는다.
export { riders, confirmer } from './rider_rush.js';
export { hold } from './ws_hold.js';
export { drivers } from './driver_location.js';
export { setup } from './common.js';

const DURATION = __ENV.DURATION || '10m';
const num = (k) => Number(__ENV[k] || 0);
const scenarios = {};

if (num('RIDER_RATE') > 0) {
  const rate = num('RIDER_RATE');
  scenarios.riders = {
    executor: 'constant-arrival-rate', exec: 'riders', rate, timeUnit: '1s', duration: DURATION,
    preAllocatedVUs: Math.max(10, rate), maxVUs: Math.max(40, rate * 4),
  };
  // 제안된 조를 바로 확정하는 한 명 (러너가 여럿이어도 1명만 돈다)
  scenarios.confirmer = { executor: 'constant-vus', exec: 'confirmer', vus: 1, duration: DURATION };
}
if (num('WS_VUS') > 0) {
  scenarios.hold = {
    executor: 'ramping-vus', exec: 'hold', startVUs: 0, gracefulRampDown: '30s',
    stages: [
      { duration: __ENV.WS_RAMP || '5m', target: num('WS_VUS') },
      { duration: DURATION, target: num('WS_VUS') },
      { duration: '1m', target: 0 },
    ],
  };
}
if (num('DRIVER_RATE') > 0 && __ENV.DRIVER_API) {
  const rate = num('DRIVER_RATE');
  scenarios.drivers = {
    executor: 'constant-arrival-rate', exec: 'drivers', rate, timeUnit: '1s', duration: DURATION,
    preAllocatedVUs: Math.max(10, rate), maxVUs: rate * 2,
  };
}

export const options = {
  scenarios,
  systemTags: ['scenario', 'status'], // 요청별 태그를 줄여 Prometheus 부담을 낮춘다 (설계 §5.9)
};
