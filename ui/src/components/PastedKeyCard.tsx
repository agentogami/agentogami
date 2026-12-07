/** the card under a message in which the person pasted a key. The host moved the key into their vault before the message was
 * kept or sent to the designer, and left a reference in its place; this card says so, and offers the two things only the person
 * may do with it: use it for one of the connections the designer asked for (as if typed on that card), or delete it. */
import { useState } from 'react';
import { KeyRound } from 'lucide-react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { deletePastedKey, listCredentials, listPastedKeys, usePastedKey } from '../api/credentialClient';
import type { ConnectionNeed } from '../api/credentialClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText } from '../i18n';
import { Badge, Button, Card, Field, IconTile } from './ui/primitives';
import './PastedKeyCard.css';

const words = (text: string) => new Set(text.toLowerCase().split(/[^\p{L}\p{N}]+/u).filter(Boolean));
function overlap(label: string, need: ConnectionNeed): number {
  const mine = words(label);
  return [...words(`${need.service} ${need.ref.replace(/_/g, ' ')}`)].filter(word => mine.has(word)).length;
}

export function PastedKeyCard({ label, pastedRef, needs }: { label: string; pastedRef: string; needs: ConnectionNeed[] }) {
  const t = useText();
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const pending = useQuery({ queryKey: ['pasted-keys', revision], retry: false, queryFn: ({ signal }) => listPastedKeys(signal) });
  // Only API key cards can take a pasted key; a database login or a mail account has its own form.
  const choices = needs.filter(need => need.kind === 'http');
  const [target, setTarget] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [used, setUsed] = useState<string | null>(null);
  // By default the connection whose name shares the most words with the key's kind ("consumer secret" for a WooCommerce secret)
  const chosen = choices.find(need => need.ref === target) ?? [...choices].sort((a, b) => overlap(label, b) - overlap(label, a))[0];
  const held = pending.data?.some(row => row.ref === pastedRef);

  async function act(kind: 'use' | 'delete') {
    if (busy) return;
    setBusy(true); setError('');
    const controller = new AbortController();
    try {
      if (kind === 'use' && chosen) {
        const current = (await listCredentials(controller.signal)).find(row => row.ref === chosen.ref);
        await usePastedKey(pastedRef, chosen.ref, current ? current.revision : null, controller.signal);
        setUsed(chosen.service);
      } else {
        await deletePastedKey(pastedRef, controller.signal);
      }
      await cache.invalidateQueries({ queryKey: ['pasted-keys'] });
    } catch {
      setError(t(kind === 'use' ? 'pastedKey.useFailed' : 'pastedKey.deleteFailed'));
    } finally { setBusy(false); }
  }

  // Studio redesign card model: while the key can still be used for a key card, this card is one the strip and the dock jump to
  return <Card className="pasted-key" aria-label={t('pastedKey.title')} data-card={!used && held && choices.length > 0 ? 'key' : undefined}>
    <div className="pasted-key__head">
      <IconTile icon={KeyRound} tone="primary" />
      <div className="pasted-key__words">
        <h3>{t('pastedKey.title')}</h3>
        <p>{t('pastedKey.body')}</p>
        <p className="pasted-key__kind"><span dir="auto" className="bidi-auto">{label}</span></p>
      </div>
    </div>
    {pending.isLoading && <p role="status">{t('pastedKey.loading')}</p>}
    {pending.isError && <p role="alert">{t('pastedKey.unavailable')}</p>}
    {used && <p role="status"><Badge tone="success" mark>{t('pastedKey.usedBadge')}</Badge> <span dir="auto" className="bidi-auto">{t('pastedKey.usedFor', { service: used })}</span></p>}
    {!used && pending.data && !held && <p role="status"><Badge>{t('pastedKey.goneBadge')}</Badge> {t('pastedKey.gone')}</p>}
    {!used && held && <div className="pasted-key__actions">
      {choices.length > 0 ? <>
        <Field label={t('pastedKey.useFor')} className="pasted-key__field">{id =>
          <select id={id} value={chosen?.ref ?? ''} disabled={busy} onChange={event => setTarget(event.target.value)}>
            {choices.map(need => <option key={need.ref} value={need.ref}>{need.service}</option>)}</select>}</Field>
        <Button variant="primary" disabled={busy || !chosen} onClick={() => void act('use')}>{t('pastedKey.use')}</Button>
      </> : <p className="pasted-key__wait">{t('pastedKey.noCardYet')}</p>}
      <Button variant="quiet" disabled={busy} onClick={() => void act('delete')}>{t('pastedKey.delete')}</Button>
    </div>}
    {error && <p role="alert">{error}</p>}
  </Card>;
}
