import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import ts from 'typescript';

import { koreaTime } from '../../../../packages/shared/src/format.ts';
import * as logic from './conversion.ts';
import { agree, idle, lost, rechecked, send, show, type Latest, type Quote } from './conversion.ts';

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

const { ConversionPanel } = load('./conversion-panel.tsx', { './conversion': logic });
const NOW = Date.parse('2026-12-29T07:00:00Z');
const QUOTE: Quote = { id: 'Q1', callId: 'C1', version: 3, headcount: 2, expiresAt: '2026-12-29T07:01:00Z' };
const CALL: Latest = { call_id: 'C1', state_version: 3, headcount: 2, trip_id: null };
const COMPARISON = { quoteId: 'Q1', rows: [['지금 방식', '단독'], ['새 방식', '동승']] };
const SHOWN = show(idle, QUOTE);
const AGREED = agree(SHOWN, CALL, NOW);
const SENDING = send(AGREED, CALL, NOW)!;
let calls: string[] = [];
function draw(consent: object, over: object = {}) {
  calls = [];
  const nodes = flat(ConversionPanel({ consent, call: CALL, now: NOW, comparison: COMPARISON, agreed: JSON.stringify(COMPARISON.rows),
    onAgree: (seen: string) => calls.push('agree', seen), onSend: () => calls.push('send'), onRecheck: () => calls.push('recheck'), ...over }));
  return {
    nodes,
    titles: nodes.filter((n) => n.type === 'Note').map((n) => n.props.title as string).join(),
    buttons: nodes.filter((n) => n.type === 'Button'),
    text: JSON.stringify(nodes),
  };
}
const names = (buttons: Node[]) => buttons.map((b) => b.props.title);

test('비교 내용·인원·기한을 보인 뒤 직접 동의해야 전환을 누를 수 있다', () => {
  const shown = draw(SHOWN);
  assert.match(shown.text, /새 방식/);
  assert.match(shown.text, /2명/);
  assert.match(shown.text, /16:01/);
  assert.deepEqual(names(shown.buttons), ['이 조건에 동의하기']);
  shown.buttons[0].props.onPress();
  assert.deepEqual(calls, ['agree', JSON.stringify(COMPARISON.rows)]); // 동의할 때 본 내용을 그대로 넘긴다
  const agreed = draw(AGREED);
  assert.deepEqual(names(agreed.buttons), ['이 방식으로 전환하기']);
  agreed.buttons[0].props.onPress();
  assert.deepEqual(calls, ['send']);
});

test('비교 내용이 없거나 다른 견적의 것이면 실행할 수 없다', () => {
  for (const comparison of [null, { quoteId: 'Q1', rows: [] }, { quoteId: 'Q0', rows: COMPARISON.rows }]) {
    for (const consent of [SHOWN, AGREED]) {
      const drawn = draw(consent, { comparison });
      assert.match(drawn.titles, /비교 내용/);
      assert.deepEqual(names(drawn.buttons), ['다시 확인']);
    }
  }
});

test('만료·인원·버전이 바뀌면 동의 버튼 없이 다시 확인하게 한다', () => {
  for (const over of [{ now: NOW + 60_000 }, { now: null }, { call: { ...CALL, headcount: 1 } }, { call: { ...CALL, state_version: 4 } }, { call: null }]) {
    const drawn = draw(AGREED, over);
    assert.match(drawn.titles, /견적을 다시/);
    assert.deepEqual(names(drawn.buttons), ['다시 확인']);
  }
});

test('처리 중·재확인·완료·견적 없음을 구분한다', () => {
  const sending = draw(SENDING).buttons;
  assert.equal(sending.length, 1);
  assert.equal(sending[0].props.busy, true);
  const unknown = lost(SENDING, SENDING);
  const recheck = draw(unknown);
  assert.match(recheck.titles, /확인하지 못했/);
  assert.deepEqual(names(recheck.buttons), ['다시 확인']);
  const done = draw(rechecked(unknown, unknown, true));
  assert.match(done.titles, /전환했어요/);
  assert.deepEqual(done.buttons, []);
  assert.deepEqual(draw(idle).nodes, []);
});

test('빈 비교 줄이나 값으로는 동의도 전환도 할 수 없다', () => {
  for (const rows of [[['', '']], [['지금 방식', ' '], ['새 방식', '']], [['지금 방식', '단독'], ['  ', '동승']], [['지금 방식', 3]], [['지금 방식']]]) {
    for (const consent of [SHOWN, AGREED]) {
      const drawn = draw(consent, { comparison: { quoteId: 'Q1', rows }, agreed: JSON.stringify(rows) });
      assert.match(drawn.titles, /비교 내용/, JSON.stringify(rows));
      assert.deepEqual(names(drawn.buttons), ['다시 확인']);
    }
  }
});

test('동의한 뒤 비교 내용이 달라지면 실행할 수 없다', () => {
  const changed = { quoteId: 'Q1', rows: [['지금 방식', '동승'], ['새 방식', '단독']] };
  for (const over of [{ comparison: changed }, { agreed: null }]) {
    const drawn = draw(AGREED, over);
    assert.match(drawn.titles, /비교 내용이 바뀌었/);
    assert.deepEqual(names(drawn.buttons), ['다시 확인']);
  }
  assert.deepEqual(names(draw(SHOWN, { comparison: changed, agreed: null }).buttons), ['이 조건에 동의하기']);
});
