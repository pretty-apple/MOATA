export const digits = (text: string) => text.replace(/[^0-9]/g, '');

export function phoneInput(text: string): string {
  const d = digits(text).slice(0, 11);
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
