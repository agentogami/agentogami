import { useEffect } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { CircleCheck, Coins } from 'lucide-react';
import { billingClient } from '../api/billingClient';
import { useAuth } from '../hooks/useAuth';
import { useBillingCatalog } from '../hooks/useBilling';
import { useBillingErrorText } from '../components/billingErrors';
import { whole } from '../components/billingFormat';
import { SignInNeeded } from '../components/SignInNeeded';
import { Button, Card, EmptyState, ErrorState, IconTile, Loader } from '../components/ui/primitives';
import { useLanguage, useText } from '../i18n';
import './Billing.css';

//  / spec B7: /billing/success?session_id=... is where Stripe sends the customer back. The page asks the host to apply the payment
// now (POST /checkout/confirm) rather than waiting for the webhook, then shows what the account has.
export function BillingSuccess() {
  const t = useText();
  const { language } = useLanguage();
  const auth = useAuth();
  const client = useQueryClient();
  const errorText = useBillingErrorText();
  const catalog = useBillingCatalog();
  const [params] = useSearchParams();
  const session = params.get('session_id');
  const confirm = useQuery({ queryKey: ['billing', 'confirm', session], enabled: Boolean(session) && auth.signedIn && Boolean(catalog.data),
    queryFn: () => billingClient.confirm(session as string), retry: false, staleTime: Infinity, refetchOnWindowFocus: false });
  const confirmed = confirm.data;
  useEffect(() => { if (confirmed) void client.invalidateQueries({ queryKey: ['billing', 'status'] }); }, [confirmed, client]);

  let body;
  if (catalog.isLoading) body = <Loader label={t('billing.loading')} />;
  else if (!catalog.data) body = <EmptyState icon={Coins} title={t('billing.off.title')} description={t('billing.off.body')}><Link className="ui-button ui-button--primary" to="/">{t('billing.off.home')}</Link></EmptyState>;
  else if (!session) body = <ErrorState title={t('billing.success.noSession.title')} description={t('billing.success.noSession.body')}>
    <Link className="ui-button" to="/settings/billing">{t('billing.success.open')}</Link></ErrorState>;
  else if (!auth.loaded) body = <Loader label={t('billing.success.confirming')} />;
  else if (!auth.signedIn) body = <SignInNeeded title={t('billing.success.signin')} signedOut={t('billing.success.signin')} icon={Coins} withSignIn />;
  else if (confirm.isLoading) body = <Loader label={t('billing.success.confirming')} />;
  else if (confirm.isError) body = <ErrorState title={t('billing.success.error.title')} description={errorText(confirm.error, 'billing.success.error.body')}>
    <div className="billing-actions"><Button onClick={() => void confirm.refetch()}>{t('billing.retry')}</Button><Link className="ui-button" to="/settings/billing">{t('billing.success.open')}</Link></div></ErrorState>;
  else if (confirmed) {
    const subscribed = Boolean(confirmed.subscription?.entitled && confirmed.plan);
    body = <Card className="billing-card" aria-labelledby="billing-success-title">
      <IconTile icon={CircleCheck} tone="success" />
      <h2 id="billing-success-title">{t('billing.success.title')}</h2>
      <p className="billing-note" role="status">{subscribed ? t('billing.success.plan', { plan: confirmed.plan?.name ?? '' }) : t('billing.success.waiting')}</p>
      <dl className="billing-stats">
        <div><dt>{t('billing.status.available')}</dt><dd>{t('billing.credits.amount', { n: whole(language, confirmed.available), unit: confirmed.unit })}</dd></div>
        {confirmed.credits > 0 && <div><dt>{t('billing.status.flex')}</dt><dd>{t('billing.credits.amount', { n: whole(language, confirmed.credits), unit: confirmed.unit })}</dd></div>}
      </dl>
      <div className="billing-actions"><Link className="ui-button ui-button--primary" to="/">{t('billing.success.start')}</Link>
        <Link className="ui-button" to="/settings/billing">{t('billing.success.open')}</Link></div>
    </Card>;
  }
  return <div className="billing-route"><div className="billing-page"><header><h1>{t('billing.success.page')}</h1></header>{body}</div></div>;
}
