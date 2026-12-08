import { useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import { ApiFixError } from '../api/client';
import { copyClient, type CopyPreview, type CopyResult, type OfferSent, type SendPreview } from '../api/copyClient';
import { useLanguage, useText, type MessageKey } from '../i18n';
import { Button, Dialog } from './ui/primitives';
import './CopyAgentDialog.css';

const refusalCodes = new Set(['not_committed_build', 'capability_not_allowed', 'skills_present', 'tools_present', 'mcp_present', 'kept_queries_present', 'sources_required',
  'too_many_sources', 'too_many_chunks', 'source_not_listed_here', 'source_of_other_workspace', 'source_not_ready', 'ocr_pending', 'index_missing', 'embedding_model_mismatch',
  'embedding_not_served', 'workspace_not_active', 'no_carryable_report', 'chunk_form_unknown', 'in_progress', 'source_changed', 'consent_changed', 'request_key_used', 'recipient_changed',
  'secret_in_text', 'residue_detected', 'validation_failed', 'index_pinned_to_other_model', 'failed', 'staging_lost', 'invalid_email', 'sender_email_unknown', 'own_email', 'rights_not_confirmed', 'offer_limit', 'draft_not_built', 'rewrite_failed']);
const requestKey = () => `copy-${crypto.randomUUID()}`;
type Mode = 'mine' | 'send';

/** Issue #111 / Preview then one consent click, in the owner's language. Every fact and the digest come from the host; the click echoes them. Phase 2 adds Send a copy by email on the same dialog. */
export function CopyAgentDialog({ workspaceId, name, onClose, onDone }: { workspaceId: string; name: string; onClose: () => void; onDone: () => void }) {
  const t = useText();
  const { language } = useLanguage();
  const lang: 'en' | 'fa' = language === 'fa' ? 'fa' : 'en';
  const cache = useQueryClient();
  const [mode, setMode] = useState<Mode>('mine');
  const [preview, setPreview] = useState<CopyPreview | null>(null);
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);
  const [result, setResult] = useState<CopyResult | null>(null);
  const [email, setEmail] = useState('');
  const [sendPreview, setSendPreview] = useState<SendPreview | null>(null);
  const [rights, setRights] = useState(false);
  const [sent, setSent] = useState<OfferSent | null>(null);
  const key = useMemo(requestKey, []);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  useEffect(() => {
    if (mode !== 'mine') return;
    const abort = new AbortController();
    copyClient.preview(workspaceId, lang, abort.signal).then(found => { if (alive.current) setPreview(found); }, () => { if (alive.current && !abort.signal.aborted) setFailed(true); });
    return () => abort.abort();
  }, [workspaceId, lang, mode]);
  async function confirm() {
    if (!preview || !preview.ok || !preview.consent || busy) return;
    setBusy(true); setRefused(null);
    try {
      const done = await copyClient.start(workspaceId, { request_key: key, spec_hash: preview.spec_hash!, sources_digest: preview.sources_digest!, travel_digest: preview.travel_digest!,
        consent_sha256: preview.consent.sha256, language: lang });
      if (!alive.current) return;
      setResult(done); onDone();
    } catch (error) {
      if (!alive.current) return;
      setRefused(error instanceof ApiFixError && error.code ? error.code : 'failed');
    } finally { if (alive.current) setBusy(false); }
  }
  async function prepareSend() {
    if (busy || !email.trim()) return;
    setBusy(true); setRefused(null); setSendPreview(null); setRights(false);
    try {
      const found = await copyClient.previewSend(workspaceId, email.trim(), lang);
      if (alive.current) setSendPreview(found);
    } catch { if (alive.current) setFailed(true); }
    finally { if (alive.current) setBusy(false); }
  }
  async function send() {
    if (!sendPreview || !sendPreview.ok || !sendPreview.consent || !rights || busy) return;
    setBusy(true); setRefused(null);
    try {
      const done = await copyClient.send(workspaceId, { email: email.trim(), request_key: key, spec_hash: sendPreview.spec_hash!, sources_digest: sendPreview.sources_digest!,
        travel_digest: sendPreview.travel_digest!, consent_sha256: sendPreview.consent.sha256, language: lang, rights_confirmed: true });
      if (!alive.current) return;
      setSent(done); onDone(); void cache.invalidateQueries({ queryKey: ['copy-offers'] });
    } catch (error) {
      if (!alive.current) return;
      setRefused(error instanceof ApiFixError && error.code ? error.code : 'failed');
    } finally { if (alive.current) setBusy(false); }
  }
  const named = (code: string) => t((refusalCodes.has(code) ? `copy.refused.${code}` : 'copy.refused.failed') as MessageKey);
  const done = result !== null || sent !== null;
  // The native modal (primitives' Dialog) moves focus in, keeps Tab inside, closes on Escape and gives focus back to the button that opened it.
  return <Dialog open title={t('copy.title', { name })} onClose={onClose}>
    <div className="copy-agent-body">
      {!done && <div className="copy-agent-modes" role="group" aria-label={t('copy.title', { name })}>
        <Button variant={mode === 'mine' ? 'primary' : 'quiet'} aria-pressed={mode === 'mine'} onClick={() => { setMode('mine'); setRefused(null); }}>{t('copy.mode.mine')}</Button>
        <Button variant={mode === 'send' ? 'primary' : 'quiet'} aria-pressed={mode === 'send'} onClick={() => { setMode('send'); setRefused(null); }}>{t('copy.mode.send')}</Button>
      </div>}
      {mode === 'mine' && <>
        {failed && <p role="alert">{t('copy.unavailable')}</p>}
        {!failed && !preview && <p>{t('copy.checking')}</p>}
        {preview && !preview.ok && <div><p>{t('copy.notAvailable')}</p><ul className="copy-agent-refusals">{preview.refusals.map(code => <li key={code}>{named(code)}</li>)}</ul></div>}
        {preview && preview.ok && !result && <>
          <p className="bidi-auto" dir="auto">{preview.consent!.text}</p>
          <p className="ui-secondary">{t('copy.counts', { documents: preview.counts.documents, passages: preview.counts.passages })}</p>
          {refused && <p role="alert">{named(refused)}</p>}
        </>}
        {result && <div><p>{t('copy.done')}</p><Link className="home-agent-link" to={`/workspaces/${encodeURIComponent(result.workspace_id)}/agent/design`}>{t('copy.open')}</Link></div>}
        <div className="ui-actions">
          {preview && preview.ok && !result && <Button variant="primary" disabled={busy} onClick={() => void confirm()}>{busy ? t('copy.working') : t('copy.confirm')}</Button>}
          <Button disabled={busy} onClick={onClose}>{result ? t('copy.close') : t('ui.cancel')}</Button>
        </div>
      </>}
      {mode === 'send' && <>
        {!sent && <div className="copy-agent-send">
          <label htmlFor="copy-send-email">{t('copy.send.emailLabel')}</label>
          <input id="copy-send-email" type="email" autoComplete="email" dir="ltr" value={email} maxLength={254} disabled={busy}
            onChange={event => { setEmail(event.target.value); setSendPreview(null); setRights(false); }} />
          <div className="ui-actions"><Button disabled={busy || !email.trim()} onClick={() => void prepareSend()}>{busy && !sendPreview ? t('copy.checking') : t('copy.send.prepare')}</Button></div>
        </div>}
        {!sent && sendPreview && !sendPreview.ok && <div><p>{t('copy.notAvailable')}</p><ul className="copy-agent-refusals">{sendPreview.refusals.map(code => <li key={code}>{named(code)}</li>)}</ul></div>}
        {!sent && sendPreview && sendPreview.ok && sendPreview.consent && <>
          <p className="bidi-auto" dir="auto">{sendPreview.consent.text}</p>
          <div className="copy-agent-documents"><p className="ui-secondary">{t('copy.send.documents', { documents: sendPreview.counts.documents, passages: sendPreview.counts.passages })}</p>
            <ul className="copy-agent-document-list">{sendPreview.documents.map(item => <li key={item} dir="auto" className="bidi-auto">{item}</li>)}</ul></div>
          <label className="copy-agent-rights"><input type="checkbox" checked={rights} disabled={busy} onChange={event => setRights(event.target.checked)} /><span>{t('copy.send.rights')}</span></label>
          {refused && <p role="alert">{named(refused)}</p>}
          <div className="ui-actions">
            <Button variant="primary" disabled={busy || !rights} onClick={() => void send()}>{busy ? t('copy.send.sending') : t('copy.send.confirm')}</Button>
            <Button disabled={busy} onClick={onClose}>{t('ui.cancel')}</Button>
          </div>
        </>}
        {sent && <div role="status"><p>{t('copy.send.sent')}</p><p className="ui-secondary">{t('copy.send.sentHint')}</p>
          <div className="ui-actions"><Button onClick={onClose}>{t('copy.close')}</Button></div></div>}
      </>}
    </div>
  </Dialog>;
}
