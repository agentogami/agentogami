import type { PayoutMethod } from '../api/billingClient';
import type { MessageKey } from '../i18n';

//  / spec B7, AFFILIATE_PROGRAM.md section 5: what an affiliate can enter for each payout method. PayPal and Interac e-Transfer need an
// email; a wire needs bank details. The host stores them as a plain object; these keys are ours. Bank details are only ever shown on the
// affiliate's own settings (masked) and on the admin's Payouts tab (in full, to send the money).
export type DetailField = { key: string; label: MessageKey; type: 'email' | 'text' };
export const payoutFields: Record<PayoutMethod, DetailField[]> = {
  paypal: [{ key: 'email', label: 'billing.payout.field.paypal', type: 'email' }],
  etransfer: [{ key: 'email', label: 'billing.payout.field.etransfer', type: 'email' }],
  wire: [
    { key: 'account_holder', label: 'billing.payout.field.holder', type: 'text' },
    { key: 'bank', label: 'billing.payout.field.bank', type: 'text' },
    { key: 'account_number', label: 'billing.payout.field.account', type: 'text' },
    { key: 'swift', label: 'billing.payout.field.swift', type: 'text' },
  ],
};
export const payoutMethodName: Record<PayoutMethod, MessageKey> = {
  paypal: 'billing.payout.method.paypal', etransfer: 'billing.payout.method.etransfer', wire: 'billing.payout.method.wire',
};
const known = new Map<string, MessageKey>([...Object.values(payoutFields).flat().map(field => [field.key, field.label] as const), ['email', 'billing.payout.field.email']]);
/** The label of a saved details key; an unknown key (the host may store more) is shown as the key. */
export const detailLabel = (key: string): MessageKey | null => known.get(key) ?? null;
