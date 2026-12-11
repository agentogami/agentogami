//  / spec B7: any 402 the platform answers with one of these codes opens the global "out of credits" dialog. The body is
// `{"detail": {"code", "message", "upgrade_url"}}` (spec B4); billingkit's own body `{"error": "<code>", "message"}` and the agent gateway's
// `{"error": {"code": "agent_paused", "message"}}` (hosts/agent_gateway.py) are read the same way.
// api/client.ts loads this file only when a 402 comes (a dynamic import), so client.ts stays one self-contained module (tests/test_fr_studio_outcome.py runs it alone).
export const paymentNeededEvent = 'agentogami:payment-needed';
export const paymentNeededCodes = ['insufficient_credits', 'plan_required', 'agent_paused'] as const;
export type PaymentNeededCode = (typeof paymentNeededCodes)[number];
/** `message` is the server's own sentence for this refusal (e.g. which limit of the plan was reached); the billing provider's dialog,
 * which listens for this event, can show it in place of its generic text, so the engine stays plan-neutral. */
export type PaymentNeeded = { code: PaymentNeededCode; message?: string };

const isCode = (value: unknown): value is PaymentNeededCode => (paymentNeededCodes as readonly unknown[]).includes(value);

/** The code a 402 body carries, if it is one the dialog handles. */
export function paymentNeededCode(body: unknown): PaymentNeededCode | null {
  if (!body || typeof body !== 'object') return null;
  const row = body as Record<string, unknown>;
  const detail = row.detail && typeof row.detail === 'object' ? (row.detail as Record<string, unknown>).code : undefined;
  const error = row.error && typeof row.error === 'object' ? (row.error as Record<string, unknown>).code : row.error;
  for (const candidate of [detail, row.code, error]) if (isCode(candidate)) return candidate;
  return null;
}

/** The server's sentence a 402 body carries, if any. */
export function paymentNeededMessage(body: unknown): string | undefined {
  if (!body || typeof body !== 'object') return undefined;
  const row = body as Record<string, unknown>;
  const nested = [row.detail, row.error].find(part => part && typeof part === 'object') as Record<string, unknown> | undefined;
  for (const candidate of [nested?.message, row.message]) if (typeof candidate === 'string' && candidate.trim()) return candidate.trim();
  return undefined;
}

/** Called with a clone of every 402 response. A body that is not one of ours (a Stripe-side payment problem, say) opens nothing. */
export function announcePaymentNeeded(response: Response): void {
  void response.json().then(body => {
    const code = paymentNeededCode(body);
    if (code) window.dispatchEvent(new CustomEvent<PaymentNeeded>(paymentNeededEvent, { detail: { code, message: paymentNeededMessage(body) } }));
  }).catch(() => undefined);
}
