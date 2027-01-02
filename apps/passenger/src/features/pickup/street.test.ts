import assert from 'node:assert/strict';
import { test } from 'node:test';

import { baseUrlOf, createPhoto, dateWords, isOwnPage, nextButton, pageOf } from './street.ts';

const M = 1 / 111_195;
const at = (east: number, north: number) => ({ lat: 37.5 + north * M, lng: 127 + (east * M) / Math.cos((37.5 * Math.PI) / 180) });
const CAR = at(0, 0);
const photo = (east: number, north: number, over = {}) => JSON.stringify({ type: 'PHOTO', ...at(east, north), pan: 77, photodate: '2026-06-24 10:34:23', ...over });
const opened = (me: ReturnType<typeof at> | null = null, canLoad = true) => {
  const store = createPhoto(canLoad);
  store.see(CAR, me);
  return store;
};

test('버튼은 도착 뒤 차에서 100m 안이거나 위치를 모를 때 나온다', () => {
  const show = (over = {}) => nextButton(null, { ride: 'R1', isArrived: true, me: at(0, 99), car: CAR, ...over }) === 'R1';
  assert.equal(show({ isArrived: false }), false);
  assert.equal(show({ isArrived: false, me: null, car: null }), false);
  assert.equal(show(), true);
  assert.equal(show({ me: at(0, 101) }), false);
  assert.equal(show({ me: null }), true);
  assert.equal(show({ car: null, me: at(0, 500) }), true);
});

test('한 번 나온 버튼은 멀어져도 남고, 배정이 바뀌면 다시 판단한다', () => {
  const far = { isArrived: true, me: at(0, 150), car: CAR };
  assert.equal(nextButton('R1', { ride: 'R1', ...far }), 'R1');
  assert.equal(nextButton('R1', { ride: 'R2', ...far }), null);
  assert.equal(nextButton('R1', { ride: 'R2', ...far, isArrived: false, me: null }), null);
});

test('50m 안의 사진만 쓴다', () => {
  for (const [meters, phase] of [[49, 'PHOTO'], [51, 'MAP']] as const) {
    const store = opened();
    store.hear(photo(0, meters));
    assert.equal(store.get().phase, phase);
  }
});

test('10m보다 멀면 차 쪽을, 가까우면 승객이 차를 보는 쪽을 본다', () => {
  const pan = (meters: number, me: ReturnType<typeof at> | null) => {
    const store = opened(me);
    store.hear(photo(0, meters));
    return store.get().pan;
  };
  assert.equal(pan(11, at(-60, 0)), 77);
  assert.ok(Math.abs(pan(9, at(-60, 0))! - 90) < 0.5);
  assert.equal(pan(9, null), null);
});

test('이상한 메시지는 버린다', () => {
  for (const raw of ['', 'x', 'null', '1', '[]', '{}', '{"type":"HELLO"}', photo(0, 0, { lat: '37' }), photo(0, 0, { lng: 999 }), photo(0, 0, { pan: null })]) {
    const store = opened();
    store.hear(raw);
    assert.equal(store.get().phase, 'LOADING', raw);
  }
});

test('인증 실패, 사진 없음, 오류, 8초 초과, 키 없음이면 지도로 바꾸고 늦게 온 사진은 버린다', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const breaks: ((store: ReturnType<typeof createPhoto>) => void)[] = [
    (store) => store.hear('{"type":"DENIED"}'), (store) => store.hear('{"type":"FAILED"}'), (store) => store.fail(), () => t.mock.timers.tick(8000),
  ];
  for (const go of breaks) {
    const store = opened();
    assert.equal(store.get().phase, 'LOADING');
    go(store);
    store.hear(photo(0, 5));
    assert.equal(store.get().phase, 'MAP');
  }
  assert.equal(opened(null, false).get().phase, 'MAP');
});

test('사진이 나온 뒤에는 인증 실패만 지도로 바꾸고, 옆 사진으로 옮기면 촬영일만 바꾼다', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const store = opened();
  store.hear(photo(0, 20));
  t.mock.timers.tick(8000);
  store.hear('{"type":"FAILED"}');
  store.hear(photo(0, 80, { photodate: '2021-03-01 10:00:00', pan: 1 }));
  assert.deepEqual([store.get().phase, store.get().pan], ['PHOTO', 77]);
  assert.match(store.get().words, /^2021년 3월/);
  store.hear('{"type":"DENIED"}');
  assert.equal(store.get().phase, 'MAP');
});

test('차 위치가 없으면 기다리다가 새 위치가 오면 한 번만 부르고, 차가 움직여도 그대로다', () => {
  const store = createPhoto(true);
  store.see(null, null);
  assert.equal(store.get().phase, 'NO_CAR');
  store.see(CAR, null);
  const first = store.get();
  assert.equal(first.phase, 'LOADING');
  store.see(at(30, 0), at(1, 1));
  store.see(null, null);
  assert.equal(store.get(), first);
});

test('배정이 바뀌거나 탑승하거나 화면을 떠난 뒤 온 결과는 버린다', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const store = opened();
  let told = 0;
  store.subscribe(() => told++);
  store.close();
  store.hear(photo(0, 5));
  store.hear('{"type":"DENIED"}');
  store.fail();
  t.mock.timers.tick(8000);
  assert.deepEqual([store.get().phase, told], ['LOADING', 0]);
});

test('촬영한 연월을 쓰고, 시각까지 있을 때만 밤이라고 한다', () => {
  const rest = '지금과 다를 수 있어요. 내 택시는 사진에 보이지 않아요.';
  const [june, old, night] = [`2026년 6월에 찍은 사진이라 ${rest}`, `예전에 찍은 사진이라 ${rest}`, ' 밤에 찍은 사진이에요.'];
  const cases: [unknown, string][] = [
    ['2026-06-24 10:34:23', june], ['2026-06-24', june], ['2026-06', june], ['2026-06-24 25:00:00', june], ['2026-06-24T23:00:00Z', june],
    ['2026-06-24 05:59:59', june + night], ['2026-06-24 06:00:00', june], ['2026-06-24 18:59:59', june], ['2026-06-24 19:00:00', june + night], ['2026-06-24 00:00:00', june + night],
    ['', old], [null, old], [undefined, old], [20260624, old], ['2026-13-01', old], ['2026-00-01', old], ['어제', old], ['<b>2026-06</b>', old],
  ];
  for (const [value, words] of cases) assert.equal(dateWords(value), words, String(value));
});

test('페이지에는 키와 차 좌표만 들어가고, 키로 스크립트를 끊을 수 없다', () => {
  const html = pageOf('k</script><script>x', CAR);
  assert.equal(html.match(/<\/script>/g)?.length, 1);
  assert.match(html, /submodules=panorama/);
  assert.ok(html.includes(String(CAR.lat)) && html.includes(String(CAR.lng)));
});

test('개발할 때는 등록된 주소를, 배포 앱은 서버 주소를 쓰고 다른 페이지로 가지 않는다', () => {
  assert.equal(baseUrlOf(true, 'http://10.0.2.2:8000'), 'http://localhost:8000');
  assert.equal(baseUrlOf(false, 'https://api.example.com/v1?x=1'), 'https://api.example.com');
  assert.deepEqual([baseUrlOf(false, undefined), baseUrlOf(false, 'x')], ['', '']);
  const go = (url: string) => isOwnPage(url, 'http://localhost:8000');
  assert.deepEqual(['http://localhost:8000', 'http://localhost:8000/', 'about:blank'].map(go), [true, true, true]);
  assert.deepEqual(['https://map.naver.com/', 'nmap://x', 'intent://x', 'http://localhost:8000.evil.com/', 'http://localhost:8000/a'].map(go), [false, false, false, false, false]);
});

test('사진을 찾은 뒤 사진 조각을 하나도 못 받으면 지도로 바꾼다', () => {
  const store = opened();
  store.hear(photo(0, 5));
  assert.equal(store.get().phase, 'PHOTO');
  store.hear('{"type":"BLANK"}');
  assert.equal(store.get().phase, 'MAP');
});

for (const [name, results, expected] of [
  ['모두 실패', [0, 0], ['BLANK']],
  ['작은 그림만 받고 실패', [56, 0], ['BLANK']],
  ['사진을 받은 뒤 일부 실패', [512, 0], []],
  ['모두 받음', [56, 512], []],
] as [string, number[], string[]][])
  test(`웹뷰 페이지는 사진 조각을 못 받았을 때만 알린다: ${name}`, () => {
    const said: string[] = [];
    let report!: (list: object) => void;
    const script = /<script>([\s\S]*)<\/script>/.exec(pageOf('KEY', CAR))![1];
    const page = { ReactNativeWebView: { postMessage: (raw: string) => said.push(JSON.parse(raw).type) } };
    class Observer {
      isOn = true;
      constructor(run: (list: object) => void) { report = (list) => this.isOn && run(list); }
      observe() {}
      disconnect() { this.isOn = false; }
    }
    class Picture {
      naturalWidth = 0;
      onload() {}
      onerror() {}
      set src(width: string) {
        this.naturalWidth = Number(width);
        if (this.naturalWidth) this.onload();
        else this.onerror();
      }
    }
    new Function('window', 'document', 'PerformanceObserver', 'Image', script)(page, { createElement: () => ({}), head: { append() {} } }, Observer, Picture);
    for (const width of results) report({ getEntries: () => [{ initiatorType: 'img', name: String(width) }, { initiatorType: 'script', name: '0' }] });
    assert.deepEqual(said, expected);
  });
