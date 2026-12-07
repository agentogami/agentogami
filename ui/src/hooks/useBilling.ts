import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { ApiFixError } from '../api/client';
import { billingClient, type Catalog } from '../api/billingClient';
import { paymentNeededEvent } from '../api/paymentNeeded';
import { dropReferralFromAddress, cleanReferral, readReferralCookie, REF_QUERY, writeReferralCookie } from '../api/referral';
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

/** The signed-in person's plan and balance. Off until billing is on and the person is signed in. A 402 elsewhere refreshes it. */
export function useBillingStatus(options: { refreshMs?: number } = {}) {
  const revision = useApiAuthRevision();
  const { signedIn } = useAuth();
  const on = useBillingOn();
  const query = useQuery({ queryKey: ['billing', 'status', revision], enabled: on && signedIn,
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

const attachedKey = (identity: string, code: string) => `agentogami:referral-attached:${identity}:${code}`;

/** Referral capture for every page (mounted once in the shell): `?ref=CODE` -> click -> cookie; once signed in, the code is attached.
 * Nothing runs while billing is off. A first link wins: an existing cookie is kept, the new click is still counted. */
export function useReferralCapture() {
  const on = useBillingOn();
  const { signedIn, email } = useAuth();
  const [code, setCode] = useState<string | null>(() => readReferralCookie());   // the cookie's code; set again when a click makes it
  // 1. a code in the address
  useEffect(() => {
    if (!on) return;
    const wanted = cleanReferral(new URLSearchParams(window.location.search).get(REF_QUERY));
    if (!wanted) { if (new URLSearchParams(window.location.search).has(REF_QUERY)) dropReferralFromAddress(); return; }
    dropReferralFromAddress();
    // Not cancelled on cleanup: React's development double-run removes `ref` from the address on the first pass, and the cookie must still be set.
    void billingClient.click(wanted).then(result => {
      if (!result.valid) return;
      if (!readReferralCookie()) writeReferralCookie(wanted);
      setCode(readReferralCookie());
    }).catch(() => undefined);
  }, [on]);
  // 2. a signed-in person with a code in the cookie
  useEffect(() => {
    if (!on || !signedIn || !code) return;
    const key = attachedKey(email ?? 'token', code);
    try { if (sessionStorage.getItem(key)) return; } catch { /* asked again */ }
    void billingClient.attach(code).then(() => { try { sessionStorage.setItem(key, '1'); } catch { /* asked again next load */ } }).catch(() => undefined);
  }, [on, signedIn, email, code]);
}
