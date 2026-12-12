import { useQuery } from '@tanstack/react-query';
import { requestJson } from './client';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useAuth, useReadsAllowed } from '../hooks/useAuth';

/** GET /api/account/payment (hosts/account_day_limit.py `payment_state`): whether the host's start gate would start a new run for
 * this account now, and the gate's own code when it would not. A host without billing always can. */
export type PaymentState = { can_pay: boolean; code: string | null };

const OUT_READ_MS = 30_000;   // While the account cannot pay it is read again, so the line clears soon after credits are added

/** The account's payment state, from the server. Production 2026-12-11: the credits ran out while nothing in the page asked for a
 * run (a self-test going on, a live agent answering visitors), so a line that waited for a 402 in this page never showed. */
export function usePaymentState(enabled = true) {
  const revision = useApiAuthRevision();
  // asked only of someone the host answers: nobody signed in is refused (401) and a team member's role (403); the refusals stay the
  // host's, this only keeps the page from asking (each refusal was a console error on every load)
  const { allowed } = useReadsAllowed();
  const { member } = useAuth();
  return useQuery<PaymentState>({ queryKey: ['account-payment', revision], enabled: enabled && allowed && !member, retry: false, staleTime: 0,
    queryFn: ({ signal }) => requestJson<PaymentState>('/api/account/payment', { signal, cache: 'no-store' }),
    refetchInterval: query => query.state.data?.can_pay === false ? OUT_READ_MS : false });
}

/** Out of credits, by the gate's own code: a plan limit or a paused agent has its own words in the dialog, and "Add credits" would
 * mislead there. */
export const outOfCredits = (state: PaymentState | undefined): boolean => state?.can_pay === false && state.code === 'insufficient_credits';
