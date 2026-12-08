// How the console writes the host's numbers. Amounts arrive in integer micro-units of a currency (the kernel's `Cost`);
// tokens, counts and times as plain integers. Numbers use the page language's digits (Persian digits on a Persian page).

export function money(micro: number, currency: string | null, language: string): string {
  const amount = micro / 1_000_000;
  if (!currency) return number(amount, language, 4);
  // Small spend is the usual case for a model call: show enough digits that a call's cost is never 0.00.
  const digits = amount !== 0 && Math.abs(amount) < 0.1 ? 4 : 2;
  try {
    return new Intl.NumberFormat(language, { style: 'currency', currency, minimumFractionDigits: 2, maximumFractionDigits: digits }).format(amount);
  } catch {
    return `${number(amount, language, digits)} ${currency}`;
  }
}

export function number(value: number, language: string, digits = 0): string {
  return new Intl.NumberFormat(language, { maximumFractionDigits: digits }).format(value);
}

export function compact(value: number, language: string): string {
  return new Intl.NumberFormat(language, { notation: 'compact', maximumFractionDigits: 1 }).format(value);
}

export function percent(fraction: number, language: string): string {
  const format = (value: number) =>
    new Intl.NumberFormat(language, { style: 'percent', maximumFractionDigits: value < 0.1 && value > 0 ? 1 : 0 }).format(value);
  // A share too small to round to 0.1% is still not nothing (a cent of a twenty-dollar budget).
  return fraction > 0 && fraction < 0.001 ? `< ${format(0.001)}` : format(fraction);
}

/** A duration in the page language's own unit words: milliseconds under a second (unless `inSeconds`, for an axis of
 * seconds), else seconds. */
export function seconds(ms: number | null, language: string, inSeconds = false): string {
  if (ms === null) return '';
  const small = ms < 1000 && !inSeconds;
  return new Intl.NumberFormat(language, { style: 'unit', unit: small ? 'millisecond' : 'second', unitDisplay: 'narrow',
    maximumFractionDigits: small ? 0 : 1 }).format(small ? ms : ms / 1000);
}

export function bytes(value: number, language: string): string {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let size = value, unit = 0;
  while (size >= 1000 && unit < units.length - 1) { size /= 1000; unit += 1; }
  return `${number(size, language, size < 10 && unit > 0 ? 1 : 0)} ${units[unit]}`;
}

export function when(iso: string | null, language: string): string {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const today = new Date();
  const sameDay = date.toDateString() === today.toDateString();
  return sameDay
    ? date.toLocaleTimeString(language, { hour: '2-digit', minute: '2-digit' })
    : date.toLocaleString(language, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

/** "3 min ago" style, for the live feed; falls back to `when` past a day. */
export function ago(iso: string | null, language: string, now: number = Date.now()): string {
  if (!iso) return '';
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return iso;
  const s = Math.max(0, Math.round((now - then) / 1000));
  const rtf = new Intl.RelativeTimeFormat(language, { numeric: 'auto', style: 'short' });
  if (s < 45) return rtf.format(0, 'second');
  if (s < 3600) return rtf.format(-Math.round(s / 60), 'minute');
  if (s < 86400) return rtf.format(-Math.round(s / 3600), 'hour');
  return when(iso, language);
}

/** A local bucket start from the host (`2026-10-26T09:00:00`, the owner's zone, no offset): its label. */
export function bucketLabel(start: string, unit: 'hour' | 'day', language: string): string {
  const [day, time = '00:00:00'] = start.split('T');
  const [y, m, d] = day.split('-').map(Number);
  const [h, min] = time.split(':').map(Number);
  const date = new Date(y, m - 1, d, h, min);
  return unit === 'hour'
    ? date.toLocaleTimeString(language, { hour: '2-digit', minute: '2-digit' })
    : date.toLocaleDateString(language, { month: 'short', day: 'numeric' });
}

export function dayLabel(day: string, language: string): string {
  const [y, m, d] = day.split('-').map(Number);
  return new Date(y, m - 1, d).toLocaleDateString(language, { month: 'short', day: 'numeric' });
}

/** The owner's IANA zone, from the browser; UTC when the browser does not say. */
export function zone(): string {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'; } catch { return 'UTC'; }
}
