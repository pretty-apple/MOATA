import { KakaoLogin, type KakaoFound } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';

import { api, type KakaoPrefill } from '../features/auth/api';
import { Link } from '../features/auth/link';
import { Signup } from '../features/auth/signup';

export default function Kakao() {
  const router = useRouter();
  const [found, setFound] = useState<KakaoFound<KakaoPrefill> | null>(null);
  const [linking, setLinking] = useState(false);
  const home = () => router.dismissTo('/');

  if (!found)
    return <KakaoLogin<KakaoPrefill> api={api} app="driver" onBack={home} onFound={(data) => { setLinking(data.result === 'LINK_REQUIRED'); setFound(data); }} />;
  if (linking) return <Link ticket={found.kakao_ticket} phone={found.prefill.phone ?? ''} onBack={found.result === 'LINK_REQUIRED' ? home : () => setLinking(false)} />;
  return <Signup kakao={{ ticket: found.kakao_ticket, ...found.prefill, onLink: () => setLinking(true) }} />;
}
