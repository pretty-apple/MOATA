import { createContext, useContext, useState, type ReactNode } from 'react';
import type { Tokens } from '@moata/shared';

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
