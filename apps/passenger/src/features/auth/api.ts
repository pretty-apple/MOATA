import { createSession } from '@moata/shared';

export const { api, useSession } = createSession('customer');

export type KakaoPrefill = { name: string | null; gender: 'FEMALE' | 'MALE' | null; birth_date: string | null; phone: string | null };

export type Me = {
  login_id: string | null;
  name: string;
  gender: 'FEMALE' | 'MALE';
  birth_date: string;
  phone: string | null;
  is_kakao_linked: boolean;
  unpaid_amount_krw: number;
};
