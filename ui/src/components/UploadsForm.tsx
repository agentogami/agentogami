import { useState } from 'react';
import type { Uploads } from '../api/goLiveClient';
import { useText } from '../i18n';
import { Button } from './ui/primitives';

const CHOICES: ReadonlyArray<{ value: Uploads; label: 'live.uploads.off' | 'live.uploads.signedIn' | 'live.uploads.anyone' }> = [
  { value: 'off', label: 'live.uploads.off' }, { value: 'signed_in', label: 'live.uploads.signedIn' }, { value: 'anyone', label: 'live.uploads.anyone' }];

/** who may attach documents in the agent's public chat page and widget (hosts/widget_uploads.py). Off unless the person chooses
 * otherwise; each choice is said in plain words, and Save starts the agent again with it (like the starter questions). */
export function UploadsForm({ saved, signedIdentity, busy, onSave }: { saved: Uploads; signedIdentity: boolean; busy: boolean; onSave: (choice: Uploads) => Promise<boolean> }) {
  const t = useText();
  const [draft, setDraft] = useState<Uploads | null>(null);
  const [sent, setSent] = useState<Uploads | null>(null);
  const shown = draft ?? saved;
  const unchanged = shown === saved || shown === sent;
  return <form className="live-starters" aria-label={t('live.uploads.title')}
    onSubmit={event => { event.preventDefault(); if (!unchanged && !busy) void onSave(shown).then(ok => { if (ok) setSent(shown); }); }}>
    <fieldset>
      <legend>{t('live.uploads.title')}</legend>
      <p className="live-starters-hint">{t('live.uploads.hint')}</p>
      {CHOICES.map(choice => <label key={choice.value} className="live-uploads-choice">
        <input type="radio" name="live-uploads" value={choice.value} checked={shown === choice.value}
          disabled={choice.value === 'signed_in' && !signedIdentity && shown !== 'signed_in'}
          onChange={() => { setSent(null); setDraft(choice.value); }} />
        <span>{t(choice.label)}</span></label>)}
      {!signedIdentity && <p className="live-starters-hint">{t('live.uploads.noSignIn')}</p>}
    </fieldset>
    <div className="spec-review-actions"><Button type="submit" disabled={busy || unchanged}>{t('live.uploads.save')}</Button></div>
  </form>;
}
