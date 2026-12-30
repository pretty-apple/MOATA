export type Move = 'none' | 'dismissTo' | 'push';

export function moveOf(path: string, href: string, roots: string[]): Move {
  if (path === href) return 'none';
  return href === '/' || (path !== '/' && roots.includes(path)) ? 'dismissTo' : 'push';
}
