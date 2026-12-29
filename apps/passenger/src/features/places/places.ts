import type { Place } from '../ride-request/handoff';
import type {
    Favorite,
    FavoriteCreateRequest,
    FavoriteUpdateRequest,
    Label,
    Recent,
} from './api';

export const LABELS: [Label, string][] = [
    ['HOME', '집'],
    ['WORK', '회사'],
    ['SCHOOL', '학교'],
    ['ETC', '기타'],
];
export const nameLabel = (label: Label) =>
    LABELS.find(([code]) => code === label)?.[1] ?? '기타';

/** 저장된 장소에서 호출에 넘길 네 칸만 남긴다. */
export const toPlace = ({ name, address, lat, lng }: Favorite | Recent): Place => ({
    name,
    address: address ?? '',
    lat,
    lng,
});

const isSame = (a: Place, b: Place) =>
    a.name === b.name &&
    a.address === b.address &&
    a.lat === b.lat &&
    a.lng === b.lng;

/** 최근 장소에 즐겨찾기 버튼을 보일지. 주소가 없는 장소는 서버가 받지 않는다. */
export const canSave = (recent: Recent, favorites: Favorite[]) =>
    !!recent.address &&
    !favorites.some((one) => isSame(toPlace(one), toPlace(recent)));

export type Draft = { label: Label | null; place: Place | null };

export const buildFavorite = ({
    label,
    place,
}: Draft): FavoriteCreateRequest | null =>
    label && place ? { label, ...place } : null;

/** 바뀐 것만 보낸다. 장소는 이름과 위치가 어긋나지 않게 네 칸을 함께 보낸다. */
export function buildFavoriteEdit(
    old: Favorite,
    { label, place }: Draft,
): FavoriteUpdateRequest | null {
    const changes = {
        ...(label && label !== old.label ? { label } : null),
        ...(place && !isSame(place, toPlace(old)) ? place : null),
    };
    return Object.keys(changes).length ? changes : null;
}
