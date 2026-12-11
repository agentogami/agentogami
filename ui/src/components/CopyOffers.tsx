import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiFixError } from '../api/client';
import { copyClient, type CopyResult, type OfferScreen, type ReceivedOffer, type SentOffer } from '../api/copyClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useAuth } from '../hooks/useAuth';
import { useLanguage, useText, type MessageKey } from '../i18n';
import { Badge, Button, Dialog } from './ui/primitives';
import './CopyOffers.css';

const offerCodes = new Set(['offer_unavailable', 'offer_revoked', 'offer_declined', 'offer_expired', 'offer_failed', 'offer_being_accepted', 'in_progress', 'consent_changed',
  'recipient_cannot_build', 'index_pinned_to_other_model', 'failed', 'already_accepted']);

/** Issue #111 /  phase 2: offers of a copy, on the Home page. Received: open the consent screen, Accept or Decline. Sent: revoke an offer not yet accepted. Each party sees only their own. */
/** Copies and offers are the owner's (a builder's request is 403 owner_only): a builder sees none of it. */
export function CopyOffers() {
  return useAuth().builder ? null : <OwnerCopyOffers />;
}

function OwnerCopyOffers() {
  const t = useText();
  const { language } = useLanguage();
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const offers = useQuery({ queryKey: ['copy-offers', revision], queryFn: ({ signal }) => copyClient.offers(signal), retry: false });
  const [opening, setOpening] = useState<ReceivedOffer | null>(null);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const refresh = async () => { await Promise.all([cache.invalidateQueries({ queryKey: ['copy-offers', revision] }), cache.invalidateQueries({ queryKey: ['agent-home', revision] })]); };
  async function revoke(item: SentOffer) {
    setBusy(item.offer_id); setError('');
    try { await copyClient.revoke(item.offer_id); await refresh(); }
    catch (reason) { setError(reason instanceof ApiFixError && reason.code ? `copy.offer.refused.${offerCodes.has(reason.code) ? reason.code : 'failed'}` : 'copy.offer.refused.failed'); }
    finally { setBusy(''); }
  }
  // The dialog sits outside the panel at a stable place in the tree: accepting removes the last offer, and the person still has to read the result.
  const empty = !offers.data || (offers.data.received.length === 0 && offers.data.sent.length === 0);
  const dialog = opening && <OfferDialog offer={opening} onClose={() => setOpening(null)} onDone={() => void refresh()} />;
  return <>{!empty && <section className="copy-offers" aria-label={t('copy.offers.title')}>
    {offers.data!.received.length > 0 && <div>
      <h2>{t('copy.offers.received')}</h2>
      <ul className="copy-offers-list">{offers.data!.received.map(item => <li key={item.offer_id} className="copy-offers-row">
        <span className="bidi-auto" dir="auto">{item.agent}</span>
        <span className="ui-secondary">{t('copy.offers.documents', { n: item.documents })}</span>
        <Button variant="primary" onClick={() => setOpening(item)}>{t('copy.offers.open')}</Button>
      </li>)}</ul>
    </div>}
    {offers.data!.sent.length > 0 && <div>
      <h2>{t('copy.offers.sent')}</h2>
      {error && <p role="alert">{t(error as MessageKey)}</p>}
      <ul className="copy-offers-list">{offers.data!.sent.map(item => <li key={item.offer_id} className="copy-offers-row">
        <span className="bidi-auto" dir="auto">{item.agent ?? t('copy.offers.closed')}</span>
        <span className="mono" dir="ltr">{item.recipient}</span>
        <span className="ui-secondary">{new Date(item.created_at).toLocaleDateString(language === 'fa' ? 'fa' : 'en')}</span>
        <Badge tone={item.state === 'accepted' ? 'success' : item.state === 'pending' ? undefined : 'warning'}>{t(`copy.offers.state.${item.state}` as MessageKey)}</Badge>
        {/* `accepting` too: a crash can leave it idle, and the host still refuses while a copy is running. */}
        {(item.state === 'pending' || item.state === 'accepting') && <Button variant="quiet" disabled={busy === item.offer_id} onClick={() => void revoke(item)}>{t('copy.offers.revoke')}</Button>}
      </li>)}</ul>
    </div>}
  </section>}{dialog}</>;
}

function OfferDialog({ offer, onClose, onDone }: { offer: ReceivedOffer; onClose: () => void; onDone: () => void }) {
  const t = useText();
  const { language } = useLanguage();
  const lang: 'en' | 'fa' = language === 'fa' ? 'fa' : 'en';
  const [screen, setScreen] = useState<OfferScreen | null>(null);
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState('');
  const [result, setResult] = useState<CopyResult | null>(null);
  const [declined, setDeclined] = useState(false);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  useEffect(() => {
    const abort = new AbortController();
    copyClient.offer(offer.offer_id, lang, abort.signal).then(found => { if (alive.current) setScreen(found); }, () => { if (alive.current && !abort.signal.aborted) setFailed(true); });
    return () => abort.abort();
  }, [offer.offer_id, lang]);
  async function accept() {
    if (!screen?.consent || busy) return;
    setBusy(true); setRefused('');
    try {
      const done = await copyClient.accept(offer.offer_id, { consent_sha256: screen.consent.sha256, language: lang });
      if (!alive.current) return;
      setResult(done); onDone();
    } catch (reason) {
      if (!alive.current) return;
      // A 404 is a dialog gone stale: the offer closed and dropped its address since this screen opened.
      if (reason instanceof ApiFixError && reason.status === 404) setRefused('offer_unavailable');
      else setRefused(reason instanceof ApiFixError && reason.code && offerCodes.has(reason.code) ? reason.code : 'failed');
    } finally { if (alive.current) setBusy(false); }
  }
  async function decline() {
    if (busy) return;
    setBusy(true); setRefused('');
    try { await copyClient.decline(offer.offer_id); if (alive.current) { setDeclined(true); onDone(); } }
    catch { if (alive.current) setRefused('failed'); }
    finally { if (alive.current) setBusy(false); }
  }
  const unavailable = screen !== null && !screen.available;
  return <Dialog open title={t('copy.offers.dialogTitle', { name: offer.agent ?? '' })} onClose={onClose}>
    <div className="copy-agent-body">
      {failed && <p role="alert">{t('copy.unavailable')}</p>}
      {!failed && !screen && <p>{t('copy.checking')}</p>}
      {unavailable && !result && !declined && <p role="status">{t('copy.offer.refused.offer_unavailable')}</p>}
      {screen?.available && !result && !declined && <>
        <p className="bidi-auto" dir="auto">{screen.consent?.text}</p>
        <ul className="copy-agent-document-list">{screen.documents.map(item => <li key={item} dir="auto" className="bidi-auto">{item}</li>)}</ul>
        {refused && <p role="alert">{t(`copy.offer.refused.${refused}` as MessageKey)}</p>}
        <div className="ui-actions">
          <Button variant="primary" disabled={busy} onClick={() => void accept()}>{busy ? t('copy.working') : t('copy.offers.accept')}</Button>
          <Button disabled={busy} onClick={() => void decline()}>{t('copy.offers.decline')}</Button>
          <Button disabled={busy} onClick={onClose}>{t('ui.cancel')}</Button>
        </div>
      </>}
      {result && <div><p>{t('copy.offers.accepted')}</p><Link className="home-agent-link" to={`/workspaces/${encodeURIComponent(result.workspace_id)}/agent/design`}>{t('copy.open')}</Link></div>}
      {declined && <p role="status">{t('copy.offers.declined')}</p>}
      {(result || declined || unavailable) && <div className="ui-actions"><Button onClick={onClose}>{t('copy.close')}</Button></div>}
      {!result && !declined && !unavailable && !screen?.available && <div className="ui-actions"><Button disabled={busy} onClick={onClose}>{t('ui.cancel')}</Button></div>}
    </div>
  </Dialog>;
}
