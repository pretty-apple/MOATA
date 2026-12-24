import { createSession, type Tokens } from '@moata/shared';

export const { api, useSession } = createSession('customer');

export type KakaoResult = {
  result: 'LOGGED_IN' | 'LINK_REQUIRED' | 'SIGNUP_REQUIRED';
  session: Tokens | null;
  kakao_ticket: string | null;
  prefill: { name: string | null; gender: 'FEMALE' | 'MALE' | null; birth_date: string | null; phone: string | null } | null;
};

export type Me = {
  login_id: string | null;
  name: string;
  gender: 'FEMALE' | 'MALE';
  birth_date: string;
  phone: string | null;
  is_kakao_linked: boolean;
  unpaid_amount_krw: number;
};
