//  / spec B7: referral capture. `?ref=CODE` on any Studio page: POST /referrals/click, and when the code is good a first-party cookie
// `ref` for 30 days (SameSite=Lax; Secure on https). After sign-in the code is attached (POST /referrals) and it is also sent as
// `referral` at checkout. The first link wins: a cookie that is already there is never replaced.
export const REF_COOKIE = 'ref';
export const REF_QUERY = 'ref';
const THIRTY_DAYS = 30 * 24 * 60 * 60;
const CODE = /^[a-z0-9][a-z0-9_-]{2,31}$/;   // billingkit's affiliate code shape (growth.py CODE_RE)

/** The code in a `?ref=` value, lower-cased, or null when it could not be a code (nothing odd is ever sent or stored). */
export function cleanReferral(value: string | null | undefined): string | null {
  const code = (value ?? '').trim().toLowerCase();
  return CODE.test(code) ? code : null;
}

export function readReferralCookie(): string | null {
  try {
    const match = document.cookie.split('; ').find(part => part.startsWith(`${REF_COOKIE}=`));
    return match ? cleanReferral(decodeURIComponent(match.slice(REF_COOKIE.length + 1))) : null;
  } catch { return null; }
}

export function writeReferralCookie(code: string): void {
  try {
    const secure = window.location.protocol === 'https:' ? '; Secure' : '';   // a Secure cookie is dropped on plain http (local development)
    document.cookie = `${REF_COOKIE}=${encodeURIComponent(code)}; Max-Age=${THIRTY_DAYS}; Path=/; SameSite=Lax${secure}`;
  } catch { /* cookies blocked: the code is then only sent when the link is opened again */ }
}

/** Removes `ref` from the address so a reload does not count the click again. */
export function dropReferralFromAddress(): void {
  const query = new URLSearchParams(window.location.search);
  if (!query.has(REF_QUERY)) return;
  query.delete(REF_QUERY);
  const rest = query.toString();
  window.history.replaceState(window.history.state, '', `${window.location.pathname}${rest ? `?${rest}` : ''}${window.location.hash}`);
}
