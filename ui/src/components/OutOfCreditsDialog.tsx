import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { paymentNeededEvent, type PaymentNeeded, type PaymentNeededCode } from '../api/paymentNeeded';
import { useAuth } from '../hooks/useAuth';
import { useBillingCatalog } from '../hooks/useBilling';
import { Button, Dialog } from './ui/primitives';
import { percent } from './billingFormat';
import { bestSavingPercent } from './pricingMath';
import { useLanguage, useText, type MessageKey } from '../i18n';

//  / spec B7: any 402 `insufficient_credits`, `plan_required` or `agent_paused` (api/paymentNeeded.ts) opens this one dialog, wherever
// it came from. It says what happened in plain words and offers the two ways out. It sits in the shell, so it is on every page.
const words: Record<PaymentNeededCode, { title: MessageKey; body: MessageKey }> = {
  insufficient_credits: { title: 'payment.credits.title', body: 'payment.credits.body' },
  plan_required: { title: 'payment.plan.title', body: 'payment.plan.body' },
  agent_paused: { title: 'payment.paused.title', body: 'payment.paused.body' },
};

export function OutOfCreditsDialog() {
  const t = useText();
  const { language } = useLanguage();
  const catalog = useBillingCatalog().data;
  const navigate = useNavigate();
  const builder = useAuth().builder;   // billing is the owner's: a builder is told to ask them
  const [code, setCode] = useState<PaymentNeededCode | null>(null);
  const [message, setMessage] = useState<string | undefined>();
  useEffect(() => {
    const show = (event: Event) => {
      const detail = (event as CustomEvent<PaymentNeeded>).detail;
      setCode(detail.code);
      setMessage(detail.message);
    };
    window.addEventListener(paymentNeededEvent, show);
    return () => window.removeEventListener(paymentNeededEvent, show);
  }, []);
  const close = () => setCode(null);
  const go = (path: string) => { close(); navigate(path); };
  const text = code ? words[code] : words.insufficient_credits;
  // the best plan against the cheapest one-time pack, from the catalog the shell already loaded (rounded down; a plain line without it).
  const saving = catalog ? bestSavingPercent(catalog) : 0;
  const hint = saving > 0 ? t('payment.hint.save', { pct: percent(language, saving) }) : t('payment.hint.plans');
  return <Dialog open={code !== null} title={t(text.title)} onClose={close}>
    {/* A plan refusal says the server's own sentence when it sent one: only the server knows which limit was reached (live agents,
        team, keys), and the engine names no plans. The generic body only without one. Credits and a paused agent keep their own words,
        which say more than the code's short server line ("Not enough credits"). */}
    <p data-testid="payment-body">{code === 'plan_required' && message ? message : t(text.body)}</p>
    {builder ? <p className="ui-hint">{t('payment.askOwner')}</p>
      : code !== 'plan_required' && <p className="ui-hint" data-testid="plans-hint">{hint}</p>}
    <div className="ui-actions">
      {builder ? <Button variant="primary" data-dialog-autofocus onClick={close}>{t('ui.dismiss')}</Button> : <>
        <Button onClick={close}>{t('payment.later')}</Button>
        {code !== 'plan_required' && <Button onClick={() => go('/settings/billing?buy=1')}>{t('payment.buy')}</Button>}
        <Button variant="primary" data-dialog-autofocus onClick={() => go('/pricing')}>{t('payment.upgrade')}</Button>
      </>}
    </div>
  </Dialog>;
}
