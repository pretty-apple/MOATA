import { KakaoLogin, birthInput } from '@moata/shared';
import { useRouter } from 'expo-router';

import { api, type KakaoPrefill } from '../features/auth/api';
import { useSignup } from '../features/auth/signup';

export default function Kakao() {
  const router = useRouter();
  const { restart } = useSignup();
  return (
    <KakaoLogin<KakaoPrefill>
      api={api} app="customer" onBack={() => router.dismissTo('/')}
      onFound={({ result, kakao_ticket, prefill: { name, gender, birth_date, phone } }) => {
        restart({ kakaoTicket: kakao_ticket, name: name ?? '', gender: gender ?? '', birth: birthInput(birth_date ?? ''), phone: phone ?? '' });
        router.replace(result === 'LINK_REQUIRED' ? '/link' : '/signup/profile');
      }}
    />
  );
}
