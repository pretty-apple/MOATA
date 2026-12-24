import { createContext, useContext, useState, type ReactNode } from 'react';
import type { Tokens } from '@moata/shared';

/** 가입 단계 사이에 들고 다니는 값. 비밀번호가 있어서 메모리에만 두고, 화면 주소에도 넣지 않는다. */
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
  tokens: null as Tokens | null, // 가입 완료 화면을 본 뒤에 로그인한다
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
