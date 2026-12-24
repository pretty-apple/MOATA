import { createContext, useContext, useState, type ReactNode } from 'react';
import { ApiError, useIdempotencyKey, type Tokens } from '@moata/shared';
import { useRouter } from 'expo-router';

import { api } from './api';
import { isoDate } from './format';

const TERMS_VERSION = '1.0';

const EMPTY = {
  loginId: '',
  password: '',
  confirm: '',
  name: '',
  gender: '' as '' | 'FEMALE' | 'MALE',
  birth: '',
  phone: '',
  terms: { SERVICE: false, PRIVACY: false, LOCATION: false, MARKETING: false },
  kakaoTicket: null as string | null,
  tokens: null as Tokens | null,
};
type Draft = typeof EMPTY;

const Context = createContext<{ draft: Draft; update: (change: Partial<Draft>) => void; restart: (change?: Partial<Draft>) => void } | null>(null);

export function SignupProvider({ children }: { children: ReactNode }) {
  const [draft, setDraft] = useState(EMPTY);
  return (
    <Context.Provider value={{ draft, update: (change) => setDraft((old) => ({ ...old, ...change })), restart: (change) => setDraft({ ...EMPTY, ...change }) }}>
      {children}
    </Context.Provider>
  );
}

export const useSignup = () => useContext(Context)!;

export function useCreateAccount() {
  const router = useRouter();
  const { draft, update } = useSignup();
  const keyFor = useIdempotencyKey();
  return async (login: { kakao_ticket: string } | { login_id: string; password: string; password_confirm: string; phone: string; proof: string }) => {
    const body = {
      ...login, name: draft.name.trim(), gender: draft.gender, birth_date: isoDate(draft.birth),
      terms: Object.entries(draft.terms).map(([terms_code, is_agreed]) => ({ terms_code, terms_version: TERMS_VERSION, is_agreed })),
    };
    try {
      const tokens = await api.request<Tokens>('POST', '/customer/accounts', { auth: false, body, idempotencyKey: keyFor(body) });
      update({ tokens, password: '', confirm: '', ...('phone' in login ? { phone: login.phone } : null) });
      router.replace('/signup/done');
    } catch (e) {
      if (draft.kakaoTicket && e instanceof ApiError && e.code === 'PHONE_ALREADY_REGISTERED') return router.replace('/link');
      throw e;
    }
  };
}
