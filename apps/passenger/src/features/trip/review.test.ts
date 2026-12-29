import assert from 'node:assert/strict';
import { test } from 'node:test';

import { buildReview, describeReview, drawStars, listTags } from './review.ts';

test('별점을 골라야 보내고, 보이지 않는 태그는 뺀다', () => {
    assert.equal(buildReview(0, [], '좋아요'), null);
    assert.deepEqual(buildReview(5, ['SAFE_DRIVING', 'DIRTY_CAR'], '  '), {
        rating: 5,
        tags: ['SAFE_DRIVING'],
        comment: null,
    });
    assert.deepEqual(buildReview(2, ['SAFE_DRIVING', 'DIRTY_CAR'], ' 냄새가 났어요 '), {
        rating: 2,
        tags: ['DIRTY_CAR'],
        comment: '냄새가 났어요',
    });
});

test('태그 이름은 서버가 받는 모양이다', () => {
    for (const [code] of [...listTags(5), ...listTags(1)])
        assert.match(code, /^[A-Z][A-Z_]{0,29}$/);
});

test('남긴 평가를 다시 보여 준다', () => {
    assert.equal(drawStars(3), '★★★☆☆');
    const review = { rating: 5, comment: '편했어요', created_at: '' };
    assert.equal(
        describeReview({ ...review, tags: ['KIND_DRIVER', 'NEW_TAG'] }),
        '친절해요 · NEW_TAG\n편했어요',
    );
    assert.equal(describeReview({ ...review, tags: [], comment: null }), '');
});
