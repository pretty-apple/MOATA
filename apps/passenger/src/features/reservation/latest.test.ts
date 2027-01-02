import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createLatest } from './latest.ts';

/** 부를 때마다 답을 미루고, 시험이 정한 때에 끝내는 조회. */
function manual() {
    const calls: PromiseWithResolvers<string[]>[] = [];
    const latest = createLatest(() => {
        const call = Promise.withResolvers<string[]>();
        calls.push(call);
        return call.promise;
    });
    return { calls, latest };
}
const settle = () => new Promise((done) => setImmediate(done));

test('다시 부탁받지 않으면 한 번만 읽는다', async () => {
    const { calls, latest } = manual();
    latest.ask();
    const reading = latest.read();
    calls[0].resolve(['a']);
    assert.deepEqual(await reading, ['a']);
    assert.equal(calls.length, 1);
});

test('카드를 등록하고 돌아왔는데 앞선 조회가 안 끝났으면 다시 읽는다', async () => {
    const { calls, latest } = manual();
    latest.ask();
    const reading = latest.read();
    latest.ask();
    calls[0].resolve(['a']);
    await settle();
    calls[1].resolve(['a', 'b']);
    assert.deepEqual(await reading, ['a', 'b']);
});

test('앞선 조회가 실패해도 다시 읽은 답을 준다. 마지막 조회의 실패는 그대로 알린다', async () => {
    const { calls, latest } = manual();
    latest.ask();
    const first = latest.read();
    latest.ask();
    calls[0].reject(new Error('끊김'));
    await settle();
    calls[1].resolve(['b']);
    assert.deepEqual(await first, ['b']);

    latest.ask();
    const second = latest.read();
    calls[2].reject(new Error('끊김'));
    await assert.rejects(second, /끊김/);
});
