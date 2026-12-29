import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import ts from 'typescript';

import { koreaTime } from '../../../../packages/shared/src/format.ts';
import type { Option, View } from './mode-alternatives.ts';

type Node = { type: string; props: Record<string, any> };

/** 화면 파일을 바꿔 읽고 UI 부품은 이름만 남겨 그린 결과를 본다. */
function load(file: string, modules: Record<string, unknown>) {
  const { outputText } = ts.transpileModule(readFileSync(new URL(file, import.meta.url), 'utf8'),
    { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022 } });
  const jsx = (type: unknown, props: object, key?: string) => ({ type, props, key });
  const all: Record<string, unknown> = { 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'Fragment' }, react: { Fragment: 'Fragment' },
    '@moata/shared': { Button: 'Button', Note: 'Note', Rows: 'Rows', Failure: 'Failure', koreaTime }, ...modules };
  const exports: Record<string, any> = {};
  new Function('require', 'exports', outputText)((name: string) => all[name] ?? assert.fail(name), exports);
  return exports;
}
const flat = (node: any): Node[] => Array.isArray(node) ? node.flatMap(flat)
  : node?.type === 'Fragment' ? flat(node.props.children) : node ? [node] : [];

const { ModeAlternativesPanel } = load('./mode-alternatives-panel.tsx', {});
const SOLO: Option = { mode: 'SOLO', fareKrw: 12000, seconds: 610, expiresAt: '2026-12-29T07:01:00Z' };
const PARTY: Option = { mode: 'PARTY_ONLY', fareKrw: null, seconds: null, expiresAt: null };
const UNKNOWN = { mode: 'EXTERNAL_POOL', fareKrw: null, seconds: null } as const;
let calls: unknown[] = [];
function draw(view: View, current: object = UNKNOWN) {
  calls = [];
  const nodes = flat(ModeAlternativesPanel({ view, current, onOpen: (request: number, mode: string) => calls.push([request, mode]), onReload: () => calls.push('reload') }));
  return { nodes, text: JSON.stringify(nodes), buttons: nodes.filter((n) => n.type === 'Button') };
}
const names = (buttons: Node[]) => buttons.map((b) => b.props.title);

test('대안마다 비용·시간·기한을 보이고 모르는 값은 미정으로 둔다', () => {
  const { nodes } = draw({ kind: 'READY', options: [SOLO, PARTY], request: 3 });
  assert.deepEqual(nodes.filter((n) => n.type === 'Rows').map((n) => n.props.items), [
    [['예상 비용', '12,000원'], ['예상 시간', '약 11분'], ['선택 기한', '16:01']],
    [['예상 비용', '미정'], ['예상 시간', '미정'], ['선택 기한', '미정']],
  ]);
});

test('선택은 보이는 조회 번호와 방식으로 확인 진입만 알린다', () => {
  const { buttons } = draw({ kind: 'READY', options: [SOLO, PARTY], request: 3 });
  assert.deepEqual(names(buttons), ['혼자 타기 확인하기', '일행끼리 타기 확인하기']);
  buttons[1].props.onPress();
  assert.deepEqual(calls, [[3, 'PARTY_ONLY']]);
});

test('확인 중·실패·빈 결과·없음에는 옛 대안을 남기지 않는다', () => {
  for (const [kind, text, buttons] of [['LOADING', /확인하고 있어요/, []], ['ERROR', /불러오지 못했어요/, ['다시 불러오기']],
    ['EMPTY', /고를 수 있는 다른 방식이 없어요/, ['다시 불러오기']]] as const) {
    const drawn = draw({ kind, options: [] });
    assert.match(drawn.text, text);
    assert.deepEqual(names(drawn.buttons), buttons);
    assert.equal(drawn.nodes.some((n) => n.type === 'Rows'), false);
  }
  assert.deepEqual(draw({ kind: 'IDLE', options: [] }).nodes, []);
});

test('대안 묶음마다 방식으로 구별하는 key를 둔다', () => {
  const tree = ModeAlternativesPanel({ view: { kind: 'READY', options: [SOLO, PARTY], request: 3 }, current: UNKNOWN, onOpen() {}, onReload() {} });
  assert.deepEqual([tree.props.children].flat(2).map((n: any) => n?.key).filter(Boolean), ['SOLO', 'PARTY_ONLY']);
});

test('지금 방식을 선택 버튼 없이 구별하고 아는 값만 함께 보인다', () => {
  const ready = { kind: 'READY', options: [SOLO], request: 3 } as const;
  const known = draw(ready as never, { mode: 'EXTERNAL_POOL', fareKrw: 0, seconds: null });
  assert.equal(known.nodes[0].props.title, '지금 방식 · 동승하기');
  assert.deepEqual(known.nodes[1].props.items, [['예상 비용', '0원']]);
  assert.deepEqual(names(known.buttons), ['혼자 타기 확인하기']);

  const unknown = draw(ready as never, { mode: 'PARTY_ONLY', fareKrw: -1, seconds: Number.NaN });
  assert.equal(unknown.nodes[0].props.title, '지금 방식 · 일행끼리 타기');
  assert.equal(unknown.nodes.filter((n) => n.type === 'Rows').length, 1); // 대안의 것만
});
