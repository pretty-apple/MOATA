import { MainBar as Bar, moveOf } from '@moata/shared';
import { usePathname, useRouter } from 'expo-router';

const ROOTS = ['/', '/me/trips', '/me'] as const;

export function MainBar({ active, pickupId }: { active: '택시 호출' | '이용 내역' | '마이'; pickupId?: string | null }) {
  const router = useRouter();
  const path = usePathname();
  const go = (href: (typeof ROOTS)[number]) => () => {
    const move = moveOf(path, href, [...ROOTS]);
    if (move !== 'none') router[move](href);
  };
  return (
    <Bar
      active={active}
      items={[
        { name: '택시 호출', icon: 'taxi', onPress: go('/') },
        { name: 'AI 차량 찾기', icon: 'find', onPress: pickupId ? () => router.push({ pathname: '/calls/[callId]/pickup', params: { callId: pickupId } }) : undefined },
        { name: '이용 내역', icon: 'list', onPress: go('/me/trips') },
        { name: '마이', icon: 'user', onPress: go('/me') },
      ]}
    />
  );
}
