import { api } from '../auth/api';
import type { Place } from '../ride-request/handoff';

export type Label = 'HOME' | 'WORK' | 'SCHOOL' | 'ETC';
export type Favorite = Place & { favorite_place_id: string; label: Label };
/** 이용을 마친 운행의 출발지와 목적지. 서버가 최근 6곳만 준다. */
export type Recent = Omit<Place, 'address'> & {
    recent_place_id: string;
    address: string | null;
    last_used_at: string;
};
export type FavoriteCreateRequest = Place & { label: Label };
/** 보낸 칸만 바뀐다. */
export type FavoriteUpdateRequest = Partial<FavoriteCreateRequest>;

const FAVORITES = '/customer/me/favorite-places';
const RECENTS = '/customer/me/recent-places';

export async function listFavorites(): Promise<Favorite[]> {
    return (await api.request<{ items: Favorite[] }>('GET', FAVORITES)).items;
}

export async function createFavorite(
    body: FavoriteCreateRequest,
): Promise<void> {
    await api.request('POST', FAVORITES, { body });
}

export async function updateFavorite(
    id: string,
    body: FavoriteUpdateRequest,
): Promise<void> {
    await api.request('PATCH', `${FAVORITES}/${encodeURIComponent(id)}`, {
        body,
    });
}

export async function deleteFavorite(id: string): Promise<void> {
    await api.request('DELETE', `${FAVORITES}/${encodeURIComponent(id)}`);
}

export async function listRecents(): Promise<Recent[]> {
    return (await api.request<{ items: Recent[] }>('GET', RECENTS)).items;
}

export async function deleteRecent(id: string): Promise<void> {
    await api.request('DELETE', `${RECENTS}/${encodeURIComponent(id)}`);
}
