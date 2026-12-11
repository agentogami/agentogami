import { ApiFixError } from '../api/client';
import { paymentNeededCodes } from '../api/paymentNeeded';

/** True when `reason` is a 402 the payment dialog answers (`api/paymentNeeded.ts`): out of credits, a plan limit, a paused agent. The
 * click's own answer already opened the dialog with the server's sentence, so the screen adds no line of its own (a generic "try again"
 * would hide the real news, and a copy of the server's sentence would say it twice). Every call that can answer 402 asks this before it
 * writes an error under a control. */
export function answeredByPaymentDialog(reason: unknown): boolean {
  return reason instanceof ApiFixError && reason.status === 402 && (paymentNeededCodes as readonly (string | undefined)[]).includes(reason.code);
}
