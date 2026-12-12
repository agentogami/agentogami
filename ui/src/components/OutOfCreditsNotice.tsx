import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { liveInboxClient } from '../api/liveInboxClient';
import { outOfCredits, usePaymentState } from '../api/paymentState';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText } from '../i18n';

/** Home's one line while the account is out of credits (the host's own gate says so: GET /api/account/payment), with the way to
 * add them: the agent header's line (StatusStrip), said where the person starts. The second sentence, that the live agents stopped
 * answering visitors, only when the account has one (the live Inbox lists the person's live agents). It blocks nothing. */
export function OutOfCreditsNotice() {
  const revision = useApiAuthRevision();
  const t = useText();
  const payment = usePaymentState();
  const out = outOfCredits(payment.data);
  const inbox = useQuery({ queryKey: ['live-inbox', revision], enabled: out, retry: false, queryFn: ({ signal }) => liveInboxClient.read(signal) });
  if (!out) return null;
  const live = (inbox.data?.agents.length ?? 0) > 0;
  return <p className="home-waiting" role="status" data-notice="no-credits">
    <span className="home-waiting-dot" aria-hidden="true" />
    <span>{t(live ? 'strip.noCreditsLive' : 'strip.noCredits')}</span>
    <Link to="/settings/billing">{t('strip.do.addCredits')}</Link>
  </p>;
}
