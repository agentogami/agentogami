import { ApiFixError } from '../api/client';
import { paymentNeededCodes } from '../api/paymentNeeded';

/** The line under a Go live control after a request failed: a 402 the payment dialog answers (`api/paymentNeeded.ts`) is not a failure
 * of the control, so it leaves no line (declining the upgrade puts the card back as it was); a 409 says the host's own sentence; anything
 * else the generic one. */
export function liveErrorLine(reason: unknown, generic: string): string {
  if (reason instanceof ApiFixError && reason.status === 402 && (paymentNeededCodes as readonly (string | undefined)[]).includes(reason.code)) return '';
  return reason instanceof ApiFixError && reason.status === 409 && reason.message ? reason.message : generic;
}
