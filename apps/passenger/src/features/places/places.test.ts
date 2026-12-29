import assert from 'node:assert/strict';
import { test } from 'node:test';

import type { Favorite, Recent } from './api.ts';
import {
    buildFavorite,
    buildFavoriteEdit,
    canSave,
    nameLabel,
    toPlace,
} from './places.ts';

const home: Favorite = {
    favorite_place_id: 'f1',
    label: 'HOME',
    name: '문정역',
    address: '서울 송파구 송파대로 지하 391',
    lat: 37.4859,
    lng: 127.1225,
};
const place = toPlace(home);
const other = { ...place, name: '잠실역', lat: 37.5133, lng: 127.1001 };

test('호출에는 저장 번호와 종류를 넘기지 않는다', () => {
    assert.deepEqual(Object.keys(place), ['name', 'address', 'lat', 'lng']);
    assert.equal(nameLabel('WORK'), '회사');
});

test('종류와 장소를 모두 골라야 등록한다', () => {
    assert.equal(buildFavorite({ label: null, place }), null);
    assert.equal(buildFavorite({ label: 'ETC', place: null }), null);
    assert.deepEqual(buildFavorite({ label: 'ETC', place }), {
        label: 'ETC',
        ...place,
    });
});

test('고칠 때는 바뀐 것만 보내고 장소는 네 칸을 함께 보낸다', () => {
    assert.equal(buildFavoriteEdit(home, { label: 'HOME', place }), null);
    assert.deepEqual(buildFavoriteEdit(home, { label: 'WORK', place }), {
        label: 'WORK',
    });
    assert.deepEqual(
        buildFavoriteEdit(home, { label: 'HOME', place: other }),
        other,
    );
});

test('이미 즐겨찾기한 곳과 주소가 없는 곳은 새로 저장하지 않는다', () => {
    const recent: Recent = {
        recent_place_id: 'r1',
        last_used_at: '2026-12-28T12:00:00Z',
        ...other,
    };
    assert.equal(canSave(recent, [home]), true);
    assert.equal(canSave({ ...recent, ...place }, [home]), false);
    assert.equal(canSave({ ...recent, address: null }, []), false);
});
