import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import ts from 'typescript';

import { koreaTime } from '../../../../packages/shared/src/format.ts';
import * as logic from './rematch-return.ts';
import type { Offer } from './rematch-return.ts';

type Node = { type: string; props: Record<string, any> };

/** 화면 파일을 바꿔 읽고 UI 부품은 이름만 남겨 그린 결과를 본다. */
function load(file: string, modules: Record<string, unknown>) {
  const { outputText } = ts.transpileModule(readFileSync(new URL(file, import.meta.url), 'utf8'),
    { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022 } });
  const jsx = (type: unknown, props: object) => ({ type, props });
  const all: Record<string, unknown> = { 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'Fragment' },
    '@moata/shared': { Button: 'Button', Note: 'Note', Rows: 'Rows', Failure: 'Failure', koreaTime }, ...modules };
  const exports: Record<string, any> = {};
  new Function('require', 'exports', outputText)((name: string) => all[name] ?? assert.fail(name), exports);
  return exports;
}
const flat = (node: any): Node[] => Array.isArray(node) ? node.flatMap(flat)
  : node?.type === 'Fragment' ? flat(node.props.children) : node ? [node] : [];

const { RematchPanel } = load('./rematch-panel.tsx', { './rematch-return': logic });
const NOW = Date.parse('2026-12-29T07:00:00Z');
const offer: Offer = {
  call_id: 'C1', trip_id: 'T1', state_version: 4, situation: 'OTHER_PARTY_CANCELED', remaining_passenger_count: 1,
  party_fare_estimate_krw: null, party_fare_cap_krw: 9000, options: ['REMATCH'], decide_by: '2026-12-29T07:05:00Z',
};
let calls: string[] = [];
function draw(over: object = {}) {
  calls = [];
  const nodes = flat(RematchPanel({ offer, shown: { callId: 'C1', tripId: 'T1', version: 4 }, now: NOW, progress: { step: 'CHOOSING' },
    onPick: () => calls.push('pick'), onRecheck: () => calls.push('recheck'), ...over }));
  return {
    nodes,
    titles: nodes.filter((n) => n.type === 'Note').map((n) => n.props.title as string),
    buttons: nodes.filter((n) => n.type === 'Button'),
  };
}
const press = (button: Node) => button.props.onPress();

test('고를 수 있을 때만 다시 찾기를 보이고 기한을 알린다', () => {
  const { titles, buttons } = draw();
  assert.deepEqual(buttons.map((b) => b.props.title), ['택시 다시 찾기']);
  assert.match(titles.join(), /16:05/);
  press(buttons[0]);
  assert.deepEqual(calls, ['pick']);
  assert.deepEqual(draw({ offer: { ...offer, options: ['FREE_CANCEL'] } }).nodes, []);
});

test('기한 경과·시각 미확인·어긋난 배차에는 선택 대신 다시 확인만 준다', () => {
  for (const [over, title] of [
    [{ now: NOW + 300_000 }, /기한이 지났어요/], [{ now: null }, /시각을 확인/], [{ shown: { callId: 'C1', tripId: 'T0', version: 4 } }, /배차가 바뀌었/],
  ] as const) {
    const { titles, buttons } = draw(over);
    assert.match(titles.join(), title);
    assert.deepEqual(buttons.map((b) => b.props.title), ['배차 다시 확인']);
    press(buttons[0]);
    assert.deepEqual(calls, ['recheck']);
  }
});

test('보내는 중에는 누를 수 없고 결과를 모르면 다시 확인만 한다', () => {
  const sending = draw({ progress: { step: 'SENDING' } }).buttons;
  assert.equal(sending.length, 1);
  assert.equal(sending[0].props.busy, true);
  const unknown = draw({ progress: { step: 'UNKNOWN' } });
  assert.match(unknown.titles.join(), /확인하지 못했/);
  assert.deepEqual(unknown.buttons.map((b) => b.props.title), ['배차 다시 확인']);
});

test('접수 뒤에는 재탐색 화면 판정만 안내하고 이전 차량은 보이지 않는다', () => {
  const cases = [
    [{ stage: 'SEARCHING', callId: 'C1' }, /다시 찾고 있어요/, 0], [{ stage: 'WAITING', callId: 'C1' }, /다시 찾고 있어요/, 0],
    [{ stage: 'PROPOSAL', callId: 'C1', proposalId: 'N', expiresAt: '2026-12-29T07:01:00Z' }, /새 동승 제안/, 1],
    [{ stage: 'PICKUP', callId: 'C1', tripId: 'T2' }, /새 배정이 확정/, 1], [{ stage: 'RECHECK', callId: 'C1' }, /확인하고 있어요/, 1],
  ] as const;
  for (const [view, title, buttons] of cases) {
    const shown = draw({ progress: { step: 'ACCEPTED', view } });
    assert.match(shown.titles.join(), title);
    assert.equal(shown.buttons.length, buttons, view.stage);
    assert.doesNotMatch(JSON.stringify(shown.nodes), /T1|T2|차량/);
  }
});

test('만료·불완전한 제안과 이전 운행은 새 소식으로 알리지 않는다', () => {
  const proposal = { stage: 'PROPOSAL', callId: 'C1', proposalId: 'N', expiresAt: '2026-12-29T07:01:00Z' };
  for (const [view, now] of [
    [proposal, NOW + 60_000], [proposal, null], [{ ...proposal, expiresAt: 'x' }, NOW],
    [{ ...proposal, expiresAt: '2027' }, NOW], [{ ...proposal, expiresAt: '2027-02-30T07:01:00Z' }, NOW],
    [{ ...proposal, expiresAt: '2027-01-01T07:00:00+24:00' }, NOW], [{ ...proposal, proposalId: ' ' }, NOW],
    [{ stage: 'PICKUP', callId: 'C1', tripId: 'T1' }, NOW], [{ stage: 'PICKUP', callId: 'C1', tripId: '' }, NOW],
  ] as const) {
    const drawn = draw({ progress: { step: 'ACCEPTED', view }, now });
    assert.match(drawn.titles.join(), /확인하고 있어요/, JSON.stringify([view, now]));
    assert.deepEqual(drawn.buttons.map((b) => b.props.title), ['배차 다시 확인']);
  }
});

test('조회 실패와 끝난 호출은 확인 중과 구별한다', () => {
  for (const [view, title, buttons] of [
    [{ stage: 'FAILED', callId: 'C1', checkedAt: null }, /불러오지 못했어요/, 1],
    [{ stage: 'ENDED', callId: 'C1', status: 'CANCELED', reason: null }, /취소됐어요/, 0],
    [{ stage: 'ENDED', callId: 'C1', status: 'UNMATCHED', reason: null }, /택시를 찾지 못했어요/, 0],
    [{ stage: 'ENDED', callId: 'C1', status: 'COMPLETED', reason: null }, /종료됐어요/, 0],
    [{ stage: 'LEFT', callId: 'C1', status: 'NO_SHOW' }, /함께 타지 않아요/, 0],
    [{ stage: 'UNAVAILABLE', code: 'CALL_NOT_FOUND' }, /볼 수 없어요/, 0],
  ] as const) {
    const drawn = draw({ progress: { step: 'ACCEPTED', view } });
    assert.match(drawn.titles.join(), title, view.stage);
    assert.equal(drawn.buttons.length, buttons, view.stage);
  }
});
