import { useState } from 'react';
import { useText } from '../i18n';
import { useNumber } from './hostPhrases';
import { Button, Field } from './ui/primitives';

/**  / Issue #85 item 6: the chat page's starter questions, set by the agent's owner. The limits are the host's
 * (`hosts/delivery.py` MAX_STARTERS and STARTER_CHARS, checked again there): at most four, one line, 1 to 120 characters.
 * An empty list is allowed: the page then offers its own one question. The words are the owner's and are drawn as text. */
export const MAX_STARTERS = 4;
export const STARTER_CHARS = 120;

const clean = (items: ReadonlyArray<string>) => [...new Set(items.map(item => item.trim()).filter(item => item !== ''))].slice(0, MAX_STARTERS);
const slots = (items: ReadonlyArray<string>) => Array.from({ length: MAX_STARTERS }, (_, index) => items[index] ?? '');

export function StartersForm({ saved, busy, onSave }: { saved: ReadonlyArray<string>; busy: boolean; onSave: (items: string[]) => Promise<boolean> }) {
  const t = useText();
  const num = useNumber();
  const [draft, setDraft] = useState<string[] | null>(null);
  const [sent, setSent] = useState<string[] | null>(null);   // what the last Save sent: the view shows it only once the deployer has written it
  const shown = draft ?? slots(saved);
  const next = clean(shown);
  const same = (items: ReadonlyArray<string>) => next.length === items.length && next.every((item, index) => item === items[index]);
  const unchanged = same(saved) || (sent !== null && same(sent));
  return <form className="live-starters" aria-label={t('live.starters.title')}
    onSubmit={event => { event.preventDefault(); if (!unchanged && !busy) void onSave(next).then(ok => { if (ok) setSent(next); }); }}>
    <fieldset>
      <legend>{t('live.starters.title')}</legend>
      <p className="live-starters-hint">{t('live.starters.hint', { max: num(STARTER_CHARS) })}</p>
      {shown.map((value, index) => <Field key={index} label={t('live.starters.item', { n: num(index + 1) })}>{id =>
        <input id={id} dir="auto" type="text" maxLength={STARTER_CHARS} value={value}
          onChange={event => { setSent(null); setDraft(shown.map((item, at) => at === index ? event.target.value.replace(/[\r\n\t]/g, ' ') : item)); }} />}</Field>)}
    </fieldset>
    <div className="spec-review-actions"><Button type="submit" disabled={busy || unchanged}>{t('live.starters.save')}</Button></div>
  </form>;
}
