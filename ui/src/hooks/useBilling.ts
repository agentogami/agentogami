import { useEffect } from 'react';
import { useQuery } from '@tanstack/react-query';
import { ApiFixError } from '../api/client';
import { billingClient, type Catalog } from '../api/billingClient';
import { paymentNeededEvent } from '../api/paymentNeeded';
import { useApiAuthRevision } from './useApiAuthRevision';
import { useAuth } from './useAuth';

//  / spec B7: the one place that knows whether billing is on and what this person's balance is.

/** The public plans, or `null` when this host has billing off (GET /api/billing/plans is 404). Everything billing-related hides on null.
 * Not signed in or not: the read is public. A failed read (host down) is not "off": `isError` is true and screens say so. */
export function useBillingCatalog() {
  return useQuery<Catalog | null>({ queryKey: ['billing', 'catalog'], queryFn: ({ signal }) => billingClient.catalog(signal),
    staleTime: 5 * 60_000, retry: false, refetchOnWindowFocus: false });
}

/** True only once the host has said billing is on. While it is unknown, or off, or the read failed: false. */
export function useBillingOn(): boolean {
  return Boolean(useBillingCatalog().data);
}

/** True only once the host has said billing is off (no plans route): a self-hosted server. Hosted-service words (billing, credits)
 * give way to this server's own then; while unknown, or when the read failed, the words stay as they were. */
export function useBillingOff(): boolean {
  return useBillingCatalog().data === null;
}

/** The signed-in person's plan and balance. Off until billing is on and the person is signed in. A 402 elsewhere refreshes it. A team
 * member is never asked for it: the balance is the account's, and the host refuses it to a member (403 `member`). */
export function useBillingStatus(options: { refreshMs?: number } = {}) {
  const revision = useApiAuthRevision();
  const { signedIn, member } = useAuth();
  const on = useBillingOn();
  const query = useQuery({ queryKey: ['billing', 'status', revision], enabled: on && signedIn && !member,
    queryFn: ({ signal }) => billingClient.status(signal), staleTime: 15_000, refetchInterval: options.refreshMs ?? false,
    retry: (count, error) => count < 1 && !(error instanceof ApiFixError), refetchOnWindowFocus: true });
  const { refetch } = query;
  useEffect(() => {
    const again = () => { void refetch(); };
    window.addEventListener(paymentNeededEvent, again);
    return () => window.removeEventListener(paymentNeededEvent, again);
  }, [refetch]);
  return query;
}
