import assert from 'node:assert/strict';
import { test } from 'node:test';

import { buildCardEdit, nameCard } from './cards.ts';

test('바뀐 것만 보낸다', () => {
    const card = { label: '생활비', is_default: false };
    assert.equal(buildCardEdit(card, ' 생활비 ', false), null);
    assert.deepEqual(buildCardEdit(card, '여행', false), { label: '여행' });
    assert.deepEqual(buildCardEdit(card, '', true), {
        label: null,
        is_default: true,
    });
    assert.equal(buildCardEdit({ label: null, is_default: true }, '', true), null);
});

test('별명이 있어도 어느 카드인지 보인다', () => {
    const card = { card_company: '신한', last_four: '1234' };
    assert.equal(nameCard({ ...card, label: null }), '신한 1234');
    assert.equal(nameCard({ ...card, label: '생활비' }), '생활비 (신한 1234)');
});
