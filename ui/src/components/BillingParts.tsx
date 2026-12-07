import { useEffect, useLayoutEffect, useRef, type ReactNode } from 'react';
import { Button } from './ui/primitives';
import { useText } from '../i18n';

//  / spec B7: small pieces the billing screens share.

/** A thin bar: `share` of the whole in the primary colour (warning when `high`). Decoration; the words beside it carry the numbers.
 * The fill is a CSS variable set on the element (the design check forbids inline styles). */
export function BillingMeter({ share, high = false }: { share: number; high?: boolean }) {
  const bar = useRef<HTMLSpanElement>(null);
  const clamped = Math.min(100, Math.max(0, Number.isFinite(share) ? share : 0));
  useLayoutEffect(() => { bar.current?.style.setProperty('--fill', String(clamped)); }, [clamped]);
  return <span ref={bar} aria-hidden="true" className="billing-meter" data-high={high || undefined}><span /></span>;
}

/** Stripe adds sales tax on top of our prices at checkout, so a screen that shows a price before a purchase says so, once, in meta
 * text (the catalog is in USD: clients/brain/billing.yaml `currency`). */
export function TaxNote() {
  const t = useText();
  return <p className="billing-meta" data-testid="tax-note">{t('billing.taxNote')}</p>;
}

/** An in-page confirmation (no browser dialog): it restates what is about to happen in an inset box, the first choice is the safe one and
 * takes focus, and the confirm button repeats the verb of the action. Escape goes back. */
export function BillingConfirm({ title, children, confirmLabel, busyLabel, busy = false, danger = false, onConfirm, onBack, backLabel, error }: {
  title: string; children?: ReactNode; confirmLabel: string; busyLabel?: string; busy?: boolean; danger?: boolean;
  onConfirm: () => void; onBack: () => void; backLabel?: string; error?: string;
}) {
  const t = useText();
  const back = useRef<HTMLButtonElement>(null);
  useEffect(() => { back.current?.focus(); }, []);
  return <div role="group" aria-label={title} className="billing-confirm" onKeyDown={event => { if (event.key === 'Escape' && !busy) { event.stopPropagation(); onBack(); } }}>
    <h3>{title}</h3>
    {children && <div className="ui-inset billing-confirm-body">{children}</div>}
    {error && <p role="alert" className="billing-error">{error}</p>}
    <div className="billing-confirm-actions">
      <Button ref={back} disabled={busy} onClick={onBack}>{backLabel ?? t('billing.back')}</Button>
      <Button variant={danger ? 'danger' : 'primary'} disabled={busy} aria-busy={busy || undefined} onClick={onConfirm}>{busy ? busyLabel ?? t('ui.working') : confirmLabel}</Button>
    </div>
  </div>;
}
