import { MainBar as Bar, moveOf } from '@moata/shared';
import { usePathname, useRouter } from 'expo-router';

const ROOTS = ['/', '/history', '/me'] as const;

export function MainBar({ active, disabled }: { active: '운행' | '내역' | '정보'; disabled?: boolean }) {
  const router = useRouter();
  const path = usePathname();
  const go = (href: (typeof ROOTS)[number]) => () => {
    const move = moveOf(path, href, [...ROOTS]);
    if (move !== 'none') router[move](href);
  };
  return (
    <Bar
      active={active} disabled={disabled}
      items={[
        { name: '운행', icon: 'taxi', onPress: go('/') },
        { name: '내역', icon: 'list', onPress: go('/history') },
        { name: '정보', icon: 'user', onPress: go('/me') },
      ]}
    />
  );
}
