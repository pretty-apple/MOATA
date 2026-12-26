import { createSession } from '@moata/shared';

export const { api, useSession } = createSession('driver');

export type KakaoPrefill = { name: string | null; phone: string | null };
