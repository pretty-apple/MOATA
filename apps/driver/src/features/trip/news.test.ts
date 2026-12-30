import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createNews, noticeOf, CHECKING } from './news.ts';

test('바뀔 때마다 한 번씩 알리고, 문구는 10초 뒤에 사라지며, 또 바뀌면 10초를 다시 센다', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const log: (string | null)[] = [];
  const news = createNews(0, (one) => void log.push(one && one.text));
  assert.equal(news.update(undefined), false);
  assert.equal(news.update({ count: 1, name: '강남역' }), true);
  assert.equal(news.update({ count: 1, name: '강남역' }), false);
  t.mock.timers.tick(6000);
  news.update({ count: 2, name: '선릉역' });
  t.mock.timers.tick(9999);
  assert.deepEqual(log, ['목적지가 바뀌었어요. 강남역 방향으로 안내할게요', '목적지가 바뀌었어요. 선릉역 방향으로 안내할게요']);
  t.mock.timers.tick(1);
  assert.equal(log.at(-1), null);
  assert.equal(log.length, 3);
});

test('화면을 벗어나면 남은 시간을 세지 않는다', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const log: unknown[] = [];
  const news = createNews(0, (one) => void log.push(one));
  news.update({ count: 1, name: '강남역' });
  news.stop();
  t.mock.timers.tick(60_000);
  assert.equal(log.length, 1);
});

test('경로를 받았어도 변경 문구가 남고, 문구가 끝난 뒤에야 경로 오류를 보여 준다', () => {
  const news = { text: '바뀜' };
  assert.equal(noticeOf(false, news, ''), '바뀜');
  assert.equal(noticeOf(false, news, '경로 오류'), '바뀜');
  assert.equal(noticeOf(false, null, '경로 오류'), '경로 오류');
  assert.equal(noticeOf(true, news, '경로 오류'), CHECKING);
  assert.equal(noticeOf(false, null, ''), '');
});
