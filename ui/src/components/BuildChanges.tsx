import { useState } from 'react';
import { useText, type MessageKey } from '../i18n';
import { Button } from './ui/primitives';
import { changeView, type ChangeView } from './changeDiff';
import type { BuildChange, ConnectionChange } from './buildCardFields';

/** what a rebuild changes, on the build card. One line per changed part (a summary from the whole before and after the host
 * sent), and for a text, behind one "Show the change" control, the pieces it adds and removes (`changeDiff`). Display only:
 * the approval binds the manifest these were computed from, never this text. */
const FIELD_LABELS: Record<string, MessageKey> = {
  purpose: 'buildcard.purpose', instructions: 'buildcard.changes.field.instructions', model: 'buildcard.model',
  profile: 'buildcard.profile', audience: 'buildcard.audience', knowledge_sources: 'buildcard.knowledge',
  data_sources: 'buildcard.changes.field.dataSources', pinned_knowledge: 'buildcard.knowledge.pinned', assumed: 'buildcard.assumed',
  connections: 'buildcard.connections', budget_per_run: 'buildcard.perRun', compaction: 'buildcard.changes.field.compaction',
  self_test_cap: 'buildcard.cap', at_once: 'buildcard.changes.field.atOnce',
};

/** What changed inside one connection, in the order it is said. */
const PARTS: [Exclude<keyof ConnectionChange, 'name'>, MessageKey][] = [['atOnce', 'buildcard.changes.changed.atOnce'],
  ['asks', 'buildcard.changes.changed.asks'], ['added', 'buildcard.changes.changed.new'], ['removed', 'buildcard.changes.changed.gone']];

function Change({ change, connections }: { change: BuildChange; connections: (list: string[]) => string[] }) {
  const t = useText();
  const [open, setOpen] = useState(false);
  const view: ChangeView = changeView(change.from, change.to);
  // the connections' lists hold module ids: each is said by what the person called it, as on the card below
  const named = (list: string[]) => change.field === 'connections' ? connections(list) : list;
  const label = FIELD_LABELS[change.field] ? t(FIELD_LABELS[change.field]) : change.field;
  const none = t('buildcard.changes.none');
  const lists = view.kind === 'list' ? { added: named(view.added), removed: named(view.removed) } : { added: [], removed: [] };
  // a connection in another version is a new module: under one name on both lists it is the same connection, changed
  const both = change.field === 'connections' ? lists.added.filter(name => lists.removed.includes(name)) : [];
  const inside = (name: string) => {
    const found = change.changed.find(item => item.name === name);
    const parts = found ? PARTS.flatMap(([part, key]) => found[part].length ? [t(key, { items: found[part].join(', ') })] : []) : [];
    return parts.length ? `${name} (${parts.join('; ')})` : name;
  };
  const only = (list: string[]) => list.filter(name => !both.includes(name)).join(', ');
  const summary = view.kind === 'text' ? t('buildcard.changes.text', { added: view.added, removed: view.removed })
    : view.kind === 'list' ? [both.length ? t('buildcard.changes.changed', { items: both.map(inside).join(', ') }) : '',
      only(lists.added) ? t('buildcard.changes.added', { items: only(lists.added) }) : '',
      only(lists.removed) ? t('buildcard.changes.removed', { items: only(lists.removed) }) : ''].filter(Boolean).join(' · ')
    : t('buildcard.changes.value', { from: view.from ?? none, to: view.to ?? none });
  return <li className="build-change">
    <span><strong>{label}</strong>{': '}<span dir="auto" className="bidi-auto">{summary}</span></span>
    {/* a card for a higher limit only: it is the most a test may spend, never its price */}
    {change.field === 'self_test_cap' && <span className="build-help">{' '}{t('buildcard.cap.help')}</span>}
    {view.kind === 'text' && (view.added + view.removed) > 0 && <>
      <Button variant="secondary" aria-expanded={open} onClick={() => setOpen(value => !value)}>
        {t(open ? 'buildcard.changes.hide' : 'buildcard.changes.show')}</Button>
      {open && <ol className="build-diff" aria-label={label}>{view.pieces.map((piece, index) => piece.kind === 'same' ? null
        : <li key={`${index}:${piece.kind}`} className={`build-diff-${piece.kind}`}>
          <span className="build-diff-mark" aria-label={t(piece.kind === 'added' ? 'buildcard.changes.addedLine' : 'buildcard.changes.removedLine')}>
            {piece.kind === 'added' ? '+' : '−'}</span>
          <span translate="no" dir="auto" className="bidi-auto">{piece.text}</span></li>)}</ol>}
    </>}
  </li>;
}

export function BuildChanges({ changes, connections }: { changes: BuildChange[]; connections: (list: string[]) => string[] }) {
  const t = useText();
  return <section className="build-part" aria-label={t('buildcard.changes')}>
    <h4>{t('buildcard.changes')}</h4>
    <ul className="build-needs">{changes.map(change => <Change key={change.field} change={change} connections={connections} />)}</ul>
    <p className="build-help">{t('buildcard.changes.help')}</p>
  </section>;
}
