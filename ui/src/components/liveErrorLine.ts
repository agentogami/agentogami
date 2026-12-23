import { ApiFixError } from '../api/client';
import type { LiveView } from '../api/goLiveClient';
import { answeredByPaymentDialog } from './paymentRefusal';

/** The host's "busy, try again" answer (503, agentogami/hosts/api.py `_busy`): nothing is wrong with the version or the request. */
export const WORKSPACE_BUSY = 'The workspace is busy; try again shortly.';

/** The line under a Go live control after a request failed: a 402 the payment dialog answers (`paymentRefusal.ts`) is not a failure
 * of the control, so it leaves no line (declining the upgrade puts the card back as it was); a 409 and the busy answer say the host's own
 * sentence; anything else the generic one. */
export function liveErrorLine(reason: unknown, generic: string): string {
  if (answeredByPaymentDialog(reason)) return '';
  if (!(reason instanceof ApiFixError) || !reason.message) return generic;
  return reason.status === 409 || (reason.status === 503 && reason.message === WORKSPACE_BUSY) ? reason.message : generic;
}

/** The host's note on a live agent whose last start it could not carry out (the version before keeps serving): its own sentence, shown as
 * it is where the start was clicked, so the click never looks like it did nothing. Empty when there is no such note. */
export function keptNote(view: LiveView | undefined): string {
  return view?.status === 'live' && view.reason ? view.reason : '';
}
