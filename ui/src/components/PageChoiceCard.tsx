import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Check, ChevronDown, ExternalLink, FileText, Globe, MessageSquareText, Minus, Search } from 'lucide-react';
import { getApiAuthRevision } from '../api/client';
import { readKnowledge, selectionRefused, selectPages, webAddress } from '../api/knowledgeCardsClient';
import type { PageChoice } from '../api/knowledgeCardsClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { Badge, Button, Card, IconTile, SegmentedControl } from './ui/primitives';
import { useHostText, useNumber } from './hostPhrases';
import { money } from './money';
import { useLanguage, useText } from '../i18n';
import { useViewMode } from '../store/viewMode';
import type { MessageKey } from '../i18n';
import './PageChoiceCard.css';
import '../chat/bidi.css';

/** 05.59 / , "Choose what your agent reads". The card under the brain's message when it has mapped the client's site.
 *
 * It shows the plan the brain's own `propose_pages` call produced, grouped by the rule of the overview the brain read. The pages the
 * brain suggested are only pre-ticked: nothing is read, and nothing is sent, before the client presses the button. The click is the
 * client's own request: the same hand-off and selection as before (`handOff` starts the designer run, `selectPages` issues the
 * selection for exactly that run), with the note, if any, appended to the hand-off message. A note with no page ticked is an ordinary
 * chat message and makes no selection. Everything in the plan came from a website: shown as text, linked only when http(s). */
export const MAX_PICK = 200;      // hosts/knowledge_routes.PageSelection and ingest_pages take at most 200 addresses per selection
const PAGE_STEP = 100;            // a section shows its first 100 pages, then 100 more on each "Show more"
const SECTION_STEP = 60;          // and the list shows its first 60 sections the same way
const reading = ['selected', 'running'];

type Sent = { urls: ReadonlyArray<string>; note: string; runId: string };

/** The id the page's "Go to the card" link jumps to. */
export const PAGE_CHOICE_CARD_ID = 'page-choice-card';

export function PageChoiceCard({ workspaceId, choice, handOff, wait = 'ready', onOffer }: {
  workspaceId: string; choice: PageChoice; handOff: (text: string, platformText?: string) => Promise<string>;
  /** Quick win 3: told how many pages are ticked while the card is open and waiting for the button (null once it was pressed or when it is
   * not shown), so the page can remind a person who types instead that the card has the button. */
  onOffer?: (ticked: number | null) => void;
  /** Whether `handOff` would take the click now. Until it would, the button stays disabled and says why (a click the card invites is never refused). */
  wait?: 'ready' | 'loading' | 'working';
}) {
  const t = useText();
  const host = useHostText();
  const num = useNumber();
  const { language } = useLanguage();
  const { advanced } = useViewMode();
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const knowledgeKey = ['designer-knowledge', revision, workspaceId] as const;
  const knowledge = useQuery({ queryKey: knowledgeKey, retry: false, queryFn: ({ signal }) => readKnowledge(workspaceId, signal),
    refetchInterval: query => query.state.data?.jobs.some(job => reading.includes(job.state)) ? 2000 : false });
  const pages = useMemo(() => choice.sections.flatMap(section => section.pages), [choice]);
  const brainPick = useMemo(() => new Set(pages.filter(page => page.suggested).map(page => page.url)), [pages]);
  const [ticked, setTicked] = useState<ReadonlySet<string>>(() => brainPick);
  const [open, setOpen] = useState<ReadonlySet<string>>(() => new Set(choice.sections.filter(section => section.suggested > 0).slice(0, 1).map(section => section.route)));
  const [more, setMore] = useState<Readonly<Record<string, number>>>({});
  const [moreSections, setMoreSections] = useState(SECTION_STEP);
  const [filter, setFilter] = useState('');
  const [noteOpen, setNoteOpen] = useState(false);
  const [note, setNote] = useState('');
  const [sent, setSent] = useState<Sent | null>(null);
  const [again, setAgain] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const alive = useRef(true);
  const inFlight = useRef(false);
  const noteId = useId();
  const listId = useId();
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);

  const offering = !(knowledge.data && !knowledge.data.available) && !((sent ?? choice.selection) !== null && !again);
  useEffect(() => { onOffer?.(offering ? ticked.size : null); }, [offering, ticked.size]);   // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => () => onOffer?.(null), []);   // eslint-disable-line react-hooks/exhaustive-deps

  // A knowledge read that fails keeps the card (owner bug 2026-11-01: the card vanished while the brain pointed at it): its button
  // stays off, since the selection needs the index, and the card says why with a Retry. A deployment that reads no websites at all
  // has no plan to show (the host answers the page-choice read null then), so `available: false` still draws nothing.
  const knowledgeState = knowledge.data;
  if (knowledgeState && !knowledgeState.available) return null;
  const knowledgeFailed = knowledge.isError && !knowledge.isFetching;

  const total = choice.total;
  const retick = !!choice.pick && choice.pick.run_id !== choice.run_id;
  const picked = (urls: ReadonlyArray<string>) => urls.reduce((sum, url) => sum + (ticked.has(url) ? 1 : 0), 0);
  const count = ticked.size;
  const tooMany = count > MAX_PICK;
  const cleanNote = note.trim();
  const query = filter.trim().toLowerCase();
  const matches = (page: { title: string; path: string }) => !query || `${page.title} ${page.path}`.toLowerCase().includes(query);
  const visible = choice.sections.map(section => ({ section, hits: query ? section.pages.filter(matches) : section.pages }))
    .filter(entry => entry.hits.length > 0);
  const same = (set: ReadonlySet<string>) => set.size === ticked.size && [...set].every(url => ticked.has(url));
  const everything = total <= MAX_PICK;
  const presets: { value: 'brain' | 'all' | 'clear'; label: string; make: () => ReadonlySet<string> }[] = [
    ...(brainPick.size > 0 ? [{ value: 'brain' as const, label: `${t('pageChoice.pick.brain')} ${num(brainPick.size)}`, make: () => brainPick }] : []),
    ...(everything ? [{ value: 'all' as const, label: `${t('pageChoice.pick.all')} ${num(total)}`, make: () => new Set(pages.map(page => page.url)) }] : []),
    { value: 'clear', label: t('pageChoice.pick.clear'), make: () => new Set<string>() }];
  const pressed = presets.find(preset => same(preset.make()))?.value;

  const toggle = (urls: ReadonlyArray<string>, on: boolean) => setTicked(current => {
    const next = new Set(current);
    for (const url of urls) { if (on) next.add(url); else next.delete(url); }
    return next;
  });
  const flip = (key: string) => setOpen(current => { const next = new Set(current); if (!next.delete(key)) next.add(key); return next; });

  // What the card says once the client has chosen: from this page's own click, or from the host's record after a reload.
  const record: Sent | null = sent ?? (choice.selection ? { urls: choice.selection.urls, note: '', runId: choice.selection.run_id } : null);
  const summary = record !== null && !again;
  const job = summary && record.urls.length > 0 ? knowledgeState?.jobs.find(entry => entry.run_id === record.runId) : undefined;
  const busyNow = busy || (summary && !!job && reading.includes(job.state));

  const readLabel = count > 0 ? t(count === 1 ? 'pageChoice.read.one' : 'pageChoice.read.other', { n: count })
    : cleanNote ? t('pageChoice.sendNote') : t('pageChoice.tick');
  const canSend = wait === 'ready' && !busy && !tooMany && (count > 0 || cleanNote !== '') && (count === 0 || (knowledgeState !== undefined));

  async function send() {
    if (inFlight.current || !canSend) return;
    const started = getApiAuthRevision();
    inFlight.current = true; setBusy(true); setError('');
    const urls = choice.sections.flatMap(section => section.pages).filter(page => ticked.has(page.url)).map(page => page.url);
    // the page sentence is Studio's (`platform_text`); the note after it is the person's own words
    const sentence = urls.length === 0 ? '' : t(urls.length === 1 ? 'knowledge.handoff.pagesOne' : 'knowledge.handoff.pagesOther', { n: num(urls.length) });
    const message = urls.length === 0 ? cleanNote : sentence + (cleanNote ? `\n\n${t('pageChoice.handoff.note', { note: cleanNote })}` : '');
    try {
      // The hand-off is the person's message to the designer; the selection is issued for exactly that run.
      const runId = await handOff(message, sentence);
      if (urls.length > 0 && knowledgeState) await selectPages(knowledgeState.index, runId, urls);
      if (!alive.current) return;
      setSent({ urls, note: cleanNote, runId }); setAgain(false); setNote(''); setNoteOpen(false);
      void cache.invalidateQueries({ queryKey: knowledgeKey });
    } catch (reason) {
      if (!alive.current || started !== getApiAuthRevision()) return;
      const key: MessageKey = 'knowledge.error.refused';
      if (selectionRefused(reason)) setError(t(key));
      else setError(reason instanceof Error && reason.message ? reason.message : t('knowledge.error.generic'));
    } finally { inFlight.current = false; if (alive.current) setBusy(false); }
  }
  function chooseAgain() {
    if (record) setTicked(new Set(record.urls));
    setNote(''); setNoteOpen(false); setAgain(true); setError('');   // the earlier note was sent: a new choice starts without it
  }

  const sourceKey: MessageKey = choice.source === 'sitemap' ? 'pageChoice.source.sitemap' : 'pageChoice.source.links';
  const pagesWord = (n: number) => t(n === 1 ? 'pageChoice.pages.one' : 'pageChoice.pages.other', { n });
  const sectionsWord = (n: number) => t(n === 1 ? 'pageChoice.sections.one' : 'pageChoice.sections.other', { n });

  if (summary) {
    const noteOnly = record.urls.length === 0;
    const read = job?.pages_read ?? 0;
    const state = job?.state;
    const finished = state === 'complete' || state === 'partial';
    const counts = choice.sections.map(section => ({ route: section.route, n: section.pages.filter(page => record.urls.includes(page.url)).length }))
      .filter(entry => entry.n > 0);
    const barLabel: MessageKey = state === 'complete' ? 'pageChoice.bar.complete' : state === 'partial' ? 'pageChoice.bar.partial'
      : state === 'failed' ? 'knowledge.state.failed' : state === 'unresolved' ? 'knowledge.state.unresolved'
      : state === 'running' ? 'pageChoice.bar.running' : 'knowledge.state.selected';
    return <Card aria-labelledby={`${listId}-sent`} className="page-choice page-choice--sent" aria-busy={busyNow}>
      <div className="page-choice__sent-head">
        <IconTile icon={noteOnly || finished ? (noteOnly ? MessageSquareText : Check) : FileText} tone={finished && !noteOnly ? 'success' : 'primary'} />
        <div className="page-choice__grow">
          <h3 id={`${listId}-sent`}>{noteOnly ? t('pageChoice.sent.note') : t('pageChoice.sent.pages', { n: record.urls.length, total })}</h3>
          {counts.length > 0 && <ul className="page-choice__chips" aria-label={t('pageChoice.sent.where')}>
            {counts.map(entry => <li key={entry.route} className="page-choice__chip"><bdi className="page-choice__mono" dir="ltr">{entry.route}</bdi>
              <span className="page-choice__mono page-choice__subtle">{num(entry.n)}</span></li>)}
          </ul>}
          {record.note && <blockquote dir="auto" className="page-choice__quote bidi-auto">{record.note}</blockquote>}
        </div>
        {!busyNow && <Button variant="quiet" onClick={chooseAgain}>{t('pageChoice.again')}</Button>}
      </div>
      {!noteOnly && <div className="page-choice__progress">
        <span>{t(barLabel, { n: read, total: record.urls.length })}</span>
        <ProgressBar value={finished ? Math.max(read, 0) : read} max={record.urls.length} done={state === 'complete'} label={t('pageChoice.bar.label')} />
        <span className="page-choice__mono">{num(read)}/{num(record.urls.length)}</span>
      </div>}
      {(finished || noteOnly) && <p className="page-choice__after">{t(noteOnly ? 'pageChoice.after.note' : 'pageChoice.after.pages')}</p>}
    </Card>;
  }

  return <Card id={PAGE_CHOICE_CARD_ID} aria-labelledby={`${listId}-title`} className="page-choice" aria-busy={busyNow}>
    <div className="page-choice__head">
      <IconTile icon={Globe} />
      <div className="page-choice__grow">
        <h3 id={`${listId}-title`}>{t('pageChoice.title')}</h3>
        {/* the brain changed the ticks in a later reply (the person answered the card in words); the button still decides */}
        {retick && <p className="page-choice__updated"><Badge tone="ai">{t('pageChoice.updated')}</Badge>{' '}
          <span className="page-choice__subtle">{t('pageChoice.updated.hint')}</span></p>}
        <p className="page-choice__subtle"><bdi className="page-choice__mono" dir="ltr">{choice.host}</bdi> · {t('pageChoice.summary', {
          pages: pagesWord(total), sections: sectionsWord(choice.sections.length), source: t(sourceKey) })}{' '}{t('pageChoice.summary.hint')}</p>
        {choice.truncated && <p className="page-choice__subtle">{t('pageChoice.truncated')}</p>}
        {choice.note && <p role="note" dir="auto" className="page-choice__subtle bidi-auto">{host.phrase(choice.note)}</p>}
      </div>
    </div>
    <div className="page-choice__pick">
      <span className="page-choice__subtle">{t('pageChoice.pick.label')}</span>
      <SegmentedControl label={t('pageChoice.pick.label')} value={pressed} disabled={busy}
        options={presets.map(preset => ({ value: preset.value, label: preset.label }))}
        onChange={value => setTicked(presets.find(preset => preset.value === value)?.make() ?? new Set())} />
    </div>
    <div className="page-choice__filter">
      <label className="page-choice__filter-label">
        <span className="page-choice__sr">{t('pageChoice.filter.label')}</span>
        <Search aria-hidden="true" strokeWidth={1.75} />
        <input type="search" value={filter} placeholder={t('pageChoice.filter.placeholder')} onChange={event => setFilter(event.target.value)} />
      </label>
    </div>
    <div className="page-choice__list" id={listId}>
      {visible.length === 0 && <p role="status" className="page-choice__empty">{t('pageChoice.filter.empty', { q: filter.trim() })}</p>}
      <ul>
        {visible.slice(0, moreSections).map(({ section, hits }, index) => {
          const all = section.pages.map(page => page.url);
          const n = picked(all);
          const state = n === 0 ? 'false' : n === all.length ? 'true' : 'mixed';
          const expanded = query ? true : open.has(section.route);
          const shown = more[section.route] ?? PAGE_STEP;
          const name = section.route === '/' ? t('pageChoice.top') : sectionName(section.route);
          const examples = section.pages.map(page => page.title).filter(Boolean).slice(0, 3);
          const rest = section.total - examples.length;
          return <li key={section.route} className="page-choice__section">
            <div className="page-choice__row">
              <Tick state={state} label={t('pageChoice.section.all', { n: section.total, route: section.route })} disabled={busy} onToggle={() => toggle(all, state !== 'true')} />
              <button type="button" className="page-choice__head-button" aria-expanded={expanded} aria-controls={`${listId}-s${index}`}
                onClick={() => flip(section.route)}>
                <span className="page-choice__grow">
                  <span className="page-choice__names">
                    <bdi className="page-choice__mono page-choice__route" dir="ltr">{section.route}</bdi>
                    <bdi className="page-choice__name" dir="auto">{name}</bdi>
                    {section.suggested > 0 && <Badge tone="ai">{t('pageChoice.suggested')}</Badge>}
                  </span>
                  {/* slice 13: the page titles keep their own direction; "and 3 more" is the page's language. A preview: the section opens to every page. */}
                  <span className="page-choice__examples" data-preview="">{examples.length > 0 && <><bdi dir="auto">{examples.join(', ')}</bdi>
                    {rest > 0 ? t('pageChoice.examples.more', { n: rest }) : ''}</>}</span>
                </span>
                <span className="page-choice__amount">
                  <span>{t('pageChoice.pickedOf', { picked: n, total: section.total })}</span>
                  <Meter value={n} max={section.total} />
                </span>
                <ChevronDown aria-hidden="true" strokeWidth={1.75} className="page-choice__chevron" />
              </button>
            </div>
            {expanded && <div role="group" id={`${listId}-s${index}`} aria-label={t('pageChoice.section.pages', { route: section.route })} className="page-choice__pages">
              {hits.slice(0, shown).map(page => {
                const href = webAddress(page.url);
                const title = page.title || (page.path === '/' ? t('pageChoice.home') : page.path);
                return <div key={page.url} className="page-choice__page">
                  <Tick state={ticked.has(page.url) ? 'true' : 'false'} label={`${title} (${page.path})`} disabled={busy} onToggle={() => toggle([page.url], !ticked.has(page.url))} />
                  <span className="page-choice__grow">
                    <span className="page-choice__title"><bdi dir="auto">{title}</bdi></span>
                    <span className="page-choice__path"><bdi dir="ltr" className="page-choice__mono">{page.path}</bdi></span>
                    {page.noise.length > 0 && <span className="page-choice__subtle page-choice__noise">{t('knowledge.noise', { why: page.noise.join(', ') })}</span>}
                  </span>
                  {href && <a className="page-choice__open" href={href} target="_blank" rel="noopener noreferrer"
                    aria-label={t('pageChoice.open', { path: page.path })}><ExternalLink aria-hidden="true" strokeWidth={1.75} /></a>}
                </div>;
              })}
              {hits.length > shown && <Button variant="quiet" className="page-choice__more"
                onClick={() => setMore(current => ({ ...current, [section.route]: shown + PAGE_STEP }))}>
                {t('pageChoice.more', { n: Math.min(PAGE_STEP, hits.length - shown) })}</Button>}
            </div>}
          </li>;
        })}
      </ul>
      {visible.length > moreSections && <Button variant="quiet" className="page-choice__more" onClick={() => setMoreSections(current => current + SECTION_STEP)}>
        {t('pageChoice.moreSections', { n: Math.min(SECTION_STEP, visible.length - moreSections) })}</Button>}
    </div>
    <div className="page-choice__note">
      {!noteOpen ? <button type="button" className="page-choice__else" disabled={busy} onClick={() => setNoteOpen(true)}>
        <IconTile icon={MessageSquareText} tone="primary" />
        <span><strong>{t('pageChoice.else.title')}</strong><span className="page-choice__subtle">{t('pageChoice.else.hint')}</span></span>
      </button> : <>
        <div className="page-choice__note-head">
          <label htmlFor={noteId}>{t('pageChoice.note.label')}</label>
          <Button variant="quiet" onClick={() => { setNote(''); setNoteOpen(false); }}>{t('pageChoice.note.remove')}</Button>
        </div>
        <textarea id={noteId} rows={3} dir="auto" className="bidi-auto" value={note} maxLength={2000} disabled={busy}
          placeholder={t('pageChoice.note.placeholder')} onChange={event => setNote(event.target.value)} />
        <p className="page-choice__subtle">{t('pageChoice.note.hint')}</p>
      </>}
    </div>
    <div className="page-choice__foot">
      <div className="page-choice__grow">
        {/* DECISION-NEEDED: the owner's card spec shows a cost estimate in the footer; bakery-r2 item 1 (U4) keeps dollars out of the Simple
            view, so Simple shows pages and tokens and Advanced adds the estimated cost — see product-ux.md 05.59 and REVIEW.md Phase A. */}
        <p role="status">{t(advanced ? 'pageChoice.foot' : 'pageChoice.footSimple', { n: count, total, tokens: new Intl.NumberFormat(language, { notation: 'compact' }).format(count * choice.per_page.tokens),
          cost: money(count * choice.per_page.amount, choice.per_page.currency, language === 'en' ? undefined : language) })}</p>
        <p className="page-choice__subtle">{tooMany ? t('pageChoice.tooMany', { max: MAX_PICK, extra: count - MAX_PICK }) : t('pageChoice.estimate')}</p>
      </div>
      <Button variant="primary" disabled={!canSend} aria-busy={busy} aria-describedby={wait === 'ready' ? undefined : `${listId}-wait`} onClick={() => void send()}>{readLabel}</Button>
      {wait !== 'ready' && <p id={`${listId}-wait`} role="status" className="page-choice__subtle page-choice__wait">{t(wait === 'loading' ? 'pageChoice.wait.loading' : 'pageChoice.wait.working')}</p>}
    </div>
    {knowledgeFailed && <div role="alert" className="page-choice__error page-choice__knowledge-error">
      <p>{t('pageChoice.knowledgeError')}</p>
      <Button variant="quiet" onClick={() => void knowledge.refetch()}>{t('pageChoice.knowledgeRetry')}</Button>
    </div>}
    {error && <p role="alert" dir="auto" className="page-choice__error bidi-auto">{host.phrase(error)}</p>}
  </Card>;
}

/** A section's name from its route: `/blog` reads "Blog", `/landing-pages` "Landing pages". The route is shown beside it as it is. */
function sectionName(route: string): string {
  const word = route.replace(/^\//, '').replace(/[-_+]+/g, ' ').trim();
  return word ? word.charAt(0).toUpperCase() + word.slice(1) : route;
}

/** A tick box that can be mixed (some of a section's pages): a real button with `role="checkbox"` and `aria-checked`. */
function Tick({ state, label, disabled, onToggle }: { state: 'true' | 'false' | 'mixed'; label: string; disabled: boolean; onToggle: () => void }) {
  return <button type="button" role="checkbox" aria-checked={state} aria-label={label} disabled={disabled} className="page-choice__hit" onClick={onToggle}>
    <span className={`page-choice__box${state === 'false' ? '' : ' page-choice__box--on'}`} aria-hidden="true">
      {state === 'true' && <Check strokeWidth={3} />}{state === 'mixed' && <Minus strokeWidth={3} />}
    </span>
  </button>;
}

/** A thin bar for the share of a section that is ticked (decoration: the words beside it say the numbers). */
function Meter({ value, max }: { value: number; max: number }) {
  const bar = useRef<HTMLSpanElement>(null);
  useEffect(() => { bar.current?.style.setProperty('--share', `${max > 0 ? Math.round(100 * value / max) : 0}%`); }, [value, max]);
  return <span aria-hidden="true" className="page-choice__meter"><span ref={bar} /></span>;
}

function ProgressBar({ value, max, done, label }: { value: number; max: number; done: boolean; label: string }) {
  const bar = useRef<HTMLSpanElement>(null);
  useEffect(() => { bar.current?.style.setProperty('--share', `${max > 0 ? Math.min(100, Math.round(100 * value / max)) : 0}%`); }, [value, max]);
  return <span role="progressbar" aria-label={label} aria-valuemin={0} aria-valuemax={max} aria-valuenow={Math.min(value, max)}
    className={`page-choice__bar${done ? ' page-choice__bar--done' : ''}`}><span ref={bar} /></span>;
}
