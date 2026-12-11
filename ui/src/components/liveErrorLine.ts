import { ApiFixError } from '../api/client';
import type { LiveView } from '../api/goLiveClient';
import { answeredByPaymentDialog } from './paymentRefusal';

/** The line under a Go live control after a request failed: a 402 the payment dialog answers (`paymentRefusal.ts`) is not a failure
 * of the control, so it leaves no line (declining the upgrade puts the card back as it was); a 409 says the host's own sentence; anything
 * else the generic one. */
export function liveErrorLine(reason: unknown, generic: string): string {
  if (answeredByPaymentDialog(reason)) return '';
  return reason instanceof ApiFixError && reason.status === 409 && reason.message ? reason.message : generic;
}

/** The host's note on a live agent whose last start it could not carry out (the version before keeps serving): its own sentence, shown as
 * it is where the start was clicked, so the click never looks like it did nothing. Empty when there is no such note. */
export function keptNote(view: LiveView | undefined): string {
  return view?.status === 'live' && view.reason ? view.reason : '';
}
