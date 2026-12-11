import { ApiFixError } from '../api/client';
import { answeredByPaymentDialog } from './paymentRefusal';

/** The line under a Go live control after a request failed: a 402 the payment dialog answers (`paymentRefusal.ts`) is not a failure
 * of the control, so it leaves no line (declining the upgrade puts the card back as it was); a 409 says the host's own sentence; anything
 * else the generic one. */
export function liveErrorLine(reason: unknown, generic: string): string {
  if (answeredByPaymentDialog(reason)) return '';
  return reason instanceof ApiFixError && reason.status === 409 && reason.message ? reason.message : generic;
}
