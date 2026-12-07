//  / spec B7: how the billing screens write money, dates and amounts. Money arrives as the host's own strings ("49", "30.00", and
// every `*_display`); it is formatted for the language but never recomputed. Numbers use the language's own digits.
export function money(language: string, amount: string | number | null | undefined, currency: string): string {
  if (amount === null || amount === undefined || amount === '') return '—';
  const value = typeof amount === 'number' ? amount : Number(amount);
  if (!Number.isFinite(value)) return `${amount} ${currency.toUpperCase()}`;
  const whole = Number.isInteger(value) && !String(amount).includes('.');
  try {
    return new Intl.NumberFormat(language, { style: 'currency', currency: currency.toUpperCase(), minimumFractionDigits: whole ? 0 : 2, maximumFractionDigits: 2 }).format(value);
  } catch { return `${amount} ${currency.toUpperCase()}`; }
}

export function whole(language: string, value: number): string {
  return new Intl.NumberFormat(language).format(value);
}

/** A percent as the host sent it ("30", "12.5"). */
export function percent(language: string, value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') return '—';
  const number = Number(value);
  return Number.isFinite(number) ? `${new Intl.NumberFormat(language, { maximumFractionDigits: 2 }).format(number)}%` : `${value}%`;
}

/** A date and time with the time zone named, so "ends 8:00 AM UTC" is never read in the wrong zone. */
export function dateTime(language: string, iso: string | null | undefined): string {
  if (!iso) return '—';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '—';
  // dateStyle/timeStyle cannot be combined with timeZoneName (a TypeError), so the parts are named.
  return new Intl.DateTimeFormat(language, { year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short' }).format(date);
}

export function day(language: string, iso: string | null | undefined): string {
  if (!iso) return '—';
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? '—' : new Intl.DateTimeFormat(language, { dateStyle: 'medium' }).format(date);
}

/** `<input type="datetime-local">` value (the person's local time) to an ISO instant, and back. */
export function localInputToIso(value: string): string | null {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date.toISOString();
}
export function isoToLocalInput(iso: string | null | undefined): string {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/** Bank and PayPal details are shown back masked (AFFILIATE_PROGRAM.md section 5: never in full). */
export function maskDetail(value: string): string {
  const text = value.trim();
  if (text.includes('@')) {
    const [name, domain] = text.split('@');
    return `${name.slice(0, 1)}***@${domain}`;
  }
  return text.length <= 4 ? '••••' : `•••• ${text.slice(-4)}`;
}
