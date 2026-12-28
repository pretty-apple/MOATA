export const digits = (text: string) => text.replace(/[^0-9]/g, '');

export function phoneInput(text: string): string {
  const d = digits(text).replace(/^(820?|00)/, '0').slice(0, 11);
  return [d.slice(0, 3), d.slice(3, 7), d.slice(7)].filter(Boolean).join(' ');
}

export function birthInput(text: string): string {
  const d = digits(text).slice(0, 8);
  return [d.slice(0, 4), d.slice(4, 6), d.slice(6)].filter(Boolean).join('. ');
}

export function isoDate(text: string): string | null {
  const d = digits(text);
  const iso = `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6)}`;
  const at = new Date(`${iso}T00:00:00Z`);
  const exists = d.length === 8 && !Number.isNaN(at.getTime()) && at.toISOString().startsWith(iso);
  return exists && iso >= '1900-01-01' && at.getTime() < Date.now() ? iso : null;
}

export function isOldEnough(iso: string, now = new Date()): boolean {
  const korea = new Date(now.getTime() + 9 * 3600_000).toISOString().slice(0, 10);
  return `${Number(iso.slice(0, 4)) + 14}${iso.slice(4)}` <= korea;
}

const COMMON = ['12345678', '123456789', '1234567890', '12345678910', 'abcdefgh', 'qwerty12', '87654321', 'password', 'password1', 'password123', 'password1234', 'qwer1234', '1234qwer', 'qwerty123', 'qwerty1234', 'qwertyuiop', '1q2w3e4r', '1q2w3e4r5t', 'asdf1234', 'abcd1234', 'abc12345', 'a1234567', 'a12345678', 'q1w2e3r4', '12341234', 'iloveyou', 'asdfasdf', 'qwerqwer'];

export function passwordHint(password: string, ...personal: string[]): string {
  if (!password) return '';
  if (password.length < 8) return '8자 이상 써 주세요.';
  const lowered = password.toLowerCase();
  const weak = COMMON.includes(lowered) || new Set(lowered).size === 1 || personal.some((one) => one && (lowered.includes(one) || digits(lowered).includes(one)));
  return weak ? '쉽게 알아낼 수 있어요. 다른 비밀번호를 써 주세요.' : '';
}

export const koreaTime = (at: string) => new Date(Date.parse(at) + 9 * 3600_000).toISOString().slice(11, 16);
