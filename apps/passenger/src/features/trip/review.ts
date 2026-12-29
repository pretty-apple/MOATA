import type { Review, ReviewCreateRequest, TripDetail } from './api';

export const RATINGS = [1, 2, 3, 4, 5];

// 서버는 이름의 모양만 본다. 정해진 목록은 여기뿐이다
const GOOD: [string, string][] = [
    ['SAFE_DRIVING', '안전하게 운전해요'],
    ['KIND_DRIVER', '친절해요'],
    ['CLEAN_CAR', '차가 깨끗해요'],
    ['GOOD_ROUTE', '길을 잘 찾아요'],
];
const BAD: [string, string][] = [
    ['ROUGH_DRIVING', '운전이 거칠어요'],
    ['UNKIND_DRIVER', '불친절해요'],
    ['DIRTY_CAR', '차가 깨끗하지 않아요'],
    ['BAD_ROUTE', '길을 돌아갔어요'],
];

export const listTags = (rating: number) => (rating >= 4 ? GOOD : BAD);
export const nameTag = (tag: string) =>
    [...GOOD, ...BAD].find(([code]) => code === tag)?.[1] ?? tag;
export const drawStars = (rating: number) =>
    '★'.repeat(rating) + '☆'.repeat(5 - rating);

/** 별점을 바꿔 보이지 않게 된 태그는 보내지 않는다. */
export function buildReview(
    rating: number,
    tags: string[],
    comment: string,
): ReviewCreateRequest | null {
    if (!RATINGS.includes(rating)) return null;
    const shown = listTags(rating).map(([code]) => code);
    return {
        rating,
        tags: tags.filter((tag) => shown.includes(tag)),
        comment: comment.trim() || null,
    };
}

export const describeReview = ({ tags, comment }: Review) =>
    [tags.map(nameTag).join(' · '), comment].filter(Boolean).join('\n');

/** 서버는 내리고 결제까지 마친 운행의 평가만 받는다. */
export function getReviewState(
    trip: TripDetail,
    isPaid: boolean,
): 'DONE' | 'OPEN' | 'UNPAID' | 'NONE' {
    if (trip.review) return 'DONE';
    if (!trip.alighted_at) return 'NONE';
    return isPaid ? 'OPEN' : 'UNPAID';
}
