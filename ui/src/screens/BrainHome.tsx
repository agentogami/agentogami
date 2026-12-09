import { useEffect, useRef, useState } from 'react';
import { useQueries, useQuery, type UseQueryResult } from '@tanstack/react-query';
import { Link, Navigate, useSearchParams } from 'react-router-dom';
import { Bot } from 'lucide-react';
import { AgentAvatar, BrandMark } from '@agentogami/brand';
import { ApiFixError, getApiAuthRevision, retryTransportOnce, SessionBusyError } from '../api/client';
import { homeClient } from '../api/homeClient';
import { readNext } from '../api/nextClient';
import { homeConversationClient } from '../api/homeConversationClient';
import { questionAnswer, type DesignerHistory, type DesignerMessage } from '../api/designerClient';
import { kernelRunClient } from '../api/kernelRunClient';
import { recallSent, rememberSent } from '../api/sentMemory';
import { carriedDraft, carryDraft, dropCarriedDraft } from '../api/signInDraft';
import type { AgentHome, HomeStartBody, QuestionAnswer, WorkspaceRunResult } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useDockHeight } from '../hooks/useDockHeight';
import { useAuth } from '../hooks/useAuth';
import { isAuthFailure, SignInNeeded, SignInToSend } from '../components/SignInNeeded';
import { useKernelRun } from '../hooks/useKernelRun';
import { runOutcome } from '../runOutcome';
import { statusWords } from '../components/runWords';
import { unsavedText } from '../components/liveText';
import { BrainActionCards } from '../brain/BrainActionCards';
import { useStartBuild, type StartBuild } from '../brain/useStartBuild';
import { RunActivity } from '../components/RunActivity';
import { RunOutcomeNotice } from '../components/RunOutcomeNotice';
import { StreamingMarkdown } from '../components/ui/StreamingMarkdown';
import { choiceLabel } from '../components/TerminalQuestions';
import { SavedBadge } from '../components/SavedBadge';
import { Button, Card, EmptyState, ErrorState, Loader } from '../components/ui/primitives';
import { AgentHomeCard } from '../components/AgentHomeCard';
import { useNumber } from '../components/hostPhrases';
import { CopyOffers } from '../components/CopyOffers';
import { useText, type MessageKey } from '../i18n';
import { useInboxCount } from './Inbox';
import { HomeDigest } from '../components/HomeDigest';
import { CreditsChip } from '../components/CreditsChip';
import '../chat/bidi.css';
import './BrainHome.css';

// BF.6 (brain-first-studio §4 BF.6), Studio redesign slice 7 (plan section 1, look C "desk with dock", A on a phone): `/` is Home,
// and Home is one box. A message goes to the person's Home conversation (`POST /api/home/runs`) and the answer appears in place; nothing
// typed here creates a workspace. When the person wants a new agent the brain offers a `start_build` card: the person's click on
// it creates the agent, sends the brief as their first message there and opens Talk (`brain/useStartBuild.ts`), so there is no `/new` page
// (it redirects here, its `?brief=` and `?template=` fill the box). Beside the box: what happened this week (the digest) and the
// agents, each a living card. The run is followed as Talk follows a turn (05.13: one request key per submit, events by cursor, the result
// from the run's saved state). A turn can still end in the kernel's two terminal outputs (review fix 1): a question (`final_result`) is a
// brain message here, answered in this same box, and a work recommendation (`recommend_work`) is one plain line.
type Attempt = HomeStartBody;
const isTerminal = (status: string) => runOutcome(status).terminal;
const REFUSED = [403, 413, 415, 422];   // a 401 is a missing or expired sign-in: it offers Sign in (owner report 2026-10-27)
/** The example chips inside the empty box: each fills the box with Studio's own words and never sends (reference GuidedQuestionsList). */
const EXAMPLES = ['faq', 'site', 'woo'] as const;
/** The message box's measured height is kept on Home's scroll area, so the end of the thread is scrolled to above it. */
const homeDockOwners = ['.agent-home'] as const;
/** Compact cards: the first ones show; "See all" opens the rest in place. */
const SHOWN_AGENTS = 8;
/** brain-first-studio Appendix B (NET-NEW, "card label / brief: 60 / 2,000 characters"): a `?brief=` (the website's "Design my agent") is
 * cut here, as the host's card model caps a start_build brief (review fix 8). */
const BRIEF_CHARS = 2000;

/** The box's starting words from an old `/new` address (redirected here with its query): the website's brief, or a template's draft. */
function startingText(t: (key: MessageKey) => string, search: URLSearchParams): string {
  const brief = search.get('brief');
  if (brief && brief.trim()) return brief.slice(0, BRIEF_CHARS);
  const template = search.get('template');
  return template && (EXAMPLES as readonly string[]).includes(template) ? t(`home.template.${template}Text` as MessageKey) : '';
}

// the Home transcript is the newest 20 turns of the CURRENT conversation; "Show earlier messages" reads the page before a cursor
// (`earlier`: the oldest run on show). `anchor` is the newest page's cursor when the earlier pages were read: while the saved conversation
// moves on (a new turn moves the newest page's start), the runs between the two are read again so nothing is missing and nothing repeats.
type Earlier = { messages: DesignerMessage[]; cursor: string | null; anchor: string | null };
/** The earlier messages with a page of runs read before the newest page's new start: joined where they overlap, else replaced by the page. */
function joinEarlier(held: Earlier, page: DesignerHistory, anchor: string | null): Earlier {
  const ids = new Set(page.messages.map(message => message.id));
  return held.messages.some(message => ids.has(message.id))
    ? { messages: [...held.messages.filter(message => !ids.has(message.id)), ...page.messages], cursor: held.cursor, anchor }
    : { messages: page.messages, cursor: page.earlier, anchor };
}

export function BrainHome() {
  const revision = useApiAuthRevision();
  return <Home key={revision} revision={revision} />;
}

function Home({ revision }: { revision: number }) {
  const t = useText();
  const [search] = useSearchParams();
  const agents = useQuery({ queryKey: ['agent-home', revision], queryFn: ({ signal }) => homeClient.read(signal), retry: false });
  const history = useQuery({ queryKey: ['home-transcript', revision], retry: retryTransportOnce,
    queryFn: ({ signal }) => homeConversationClient.transcript(signal) });
  const waiting = useInboxCount();   // the top bar's own read (same query), so the line and the bar always agree
  const build = useStartBuild(revision, () => { void agents.refetch(); });
  const [text, setText] = useState(() => carriedDraft('home') ?? startingText(t, search));
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<'start' | 'refused' | 'signin' | ''>('');
  const [busyNotice, setBusyNotice] = useState(false);
  const [followed, setFollowed] = useState('');          // the run this tab started (or found busy)
  const [submitted, setSubmitted] = useState({ runId: '', text: '' });
  const [turnStatus, setTurnStatus] = useState('');
  const [earlier, setEarlier] = useState<Earlier | null>(null);      // older pages the person opened
  const [earlierBusy, setEarlierBusy] = useState(false);
  const [earlierError, setEarlierError] = useState(false);
  // Slice 7 (plan section 1, "never replayed"): the saved conversation stays folded under "Earlier talk" until the person opens it. Only a
  // turn still running when the page opened is followed at once (read from its saved state), so a reload never loses a reply on its way.
  const [oldShown, setOldShown] = useState(false);
  const latestRun = history.data?.latestRunId ?? '';
  const latest = useQuery({ queryKey: ['home-latest-run', revision, latestRun], enabled: Boolean(latestRun) && !followed, retry: false,
    staleTime: Infinity, queryFn: ({ signal }) => homeConversationClient.result('', latestRun, signal) });
  const earlierInFlight = useRef(false);
  const inFlight = useRef(false);
  const attempt = useRef<Attempt | null>(null);          // the unresolved submit: a retry keeps its exact input and request key (I10)
  const alive = useRef(true);
  const composer = useRef<HTMLTextAreaElement>(null);
  const endRef = useRef<HTMLDivElement>(null);
  const dock = useRef<HTMLDivElement>(null);
  useDockHeight(dock, homeDockOwners);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  // A visitor who never signed in is welcomed with the sign-in at the top of Home as soon as the host refused their list (a 401), not only
  // after a send (slice 7; owner report 2026-10-27); a sign-in that ended says so on the agents' list, with its Sign in button, and at the
  // top after a send or a card press. Only while the top notice shows is the draft carried (api/signInDraft.ts).
  const { neverSignedIn } = useAuth();
  const signedOut = agents.isError && isAuthFailure(agents.error);
  const signInShown = error === 'signin' || build.problem?.kind === 'signin' || (neverSignedIn && signedOut);
  useEffect(() => { if (signInShown || signedOut) carryDraft('home', text); else dropCarriedDraft('home'); }, [signInShown, signedOut, text]);
  useEffect(() => () => { if (getApiAuthRevision() === revision) dropCarriedDraft('home'); }, [revision]);
  const current = () => alive.current && revision === getApiAuthRevision();
  const stillRunning = Boolean(latest.data) && !isTerminal(latest.data!.status) && latest.data!.status !== 'interrupted';
  const runId = followed || (oldShown || stillRunning ? latestRun : '');
  const newest = history.data?.messages ?? [];
  const newestIds = new Set(newest.map(message => message.id));
  const oldHeld = !oldShown;
  const all = earlier ? [...earlier.messages.filter(message => !newestIds.has(message.id)), ...newest] : newest;
  // Old conversation held back: only the turn on screen (sent from this page, or still running) is drawn, until "Earlier talk" is pressed.
  const messages = oldHeld ? all.filter(message => runId !== '' && message.id.startsWith(`${runId}:`)) : all;
  const earlierCursor = oldHeld ? null : earlier ? earlier.cursor : history.data?.earlier ?? null;
  // The message of the run on screen: what was just sent, or what this tab remembers for a run still working after a reload (D9).
  // Bound to the run that took it: never drawn for another run on screen.
  const sentText = runId ? (submitted.runId === runId && submitted.text) || recallSent(`home:${runId}`) : '';
  const pendingSent = sentText && !messages.some(message => message.who === 'you' && message.id.startsWith(`${runId}:`) && message.text === sentText);
  const conversing = messages.length > 0 || Boolean(runId) || sending;
  const oldAvailable = oldHeld && (history.data?.messages.length ?? 0) > messages.length;
  const running = turnStatus !== '' && !isTerminal(turnStatus) && turnStatus !== 'interrupted';
  useEffect(() => { setTurnStatus(''); }, [runId]);
  // the saved conversation moved on while earlier pages are open: read the runs between them again (never a gap, never a repeat).
  const newestStart = history.data?.earlier ?? null;
  const anchor = earlier?.anchor;
  useEffect(() => {
    if (anchor === undefined || !newestStart || newestStart === anchor) return;
    const abort = new AbortController();
    homeConversationClient.transcript(abort.signal, newestStart)
      .then(page => { if (!abort.signal.aborted) setEarlier(held => held && joinEarlier(held, page, newestStart)); })
      .catch(() => { if (!abort.signal.aborted) setEarlier(null); });   // cannot be filled: fold back to the newest page ("Show earlier" reads them again)
    return () => abort.abort();
  }, [anchor, newestStart]);
  // Quick win 14: on a phone the docked box covered the last reply. Once the person opens earlier talk, the page scrolls to its end
  // (`.brain-end` leaves room for the box), so the last reply is the one in view.
  const scrolledToEnd = useRef(false);
  useEffect(() => {
    if (scrolledToEnd.current || !oldShown || messages.length === 0) return;
    scrolledToEnd.current = true;
    if (window.matchMedia('(max-width: 40rem)').matches) endRef.current?.scrollIntoView({ block: 'end' });
  }, [oldShown, messages.length]);
  useEffect(() => { if (submitted.text) endRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); }, [submitted.text, runId]);
  // Re-score 2026-12-02, item 1: the brain's answer to what this page sent (its words, a card to start the agent) arrives after the send;
  // the thread follows it to its end, so the card's button sits above the docked box (`.brain-end` leaves the box's height), not under it.
  const answered = messages.filter(message => runId !== '' && message.who === 'designer' && message.id.startsWith(`${runId}:`)).length;
  useEffect(() => {
    if (answered === 0 || submitted.runId !== runId) return;
    const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const frame = requestAnimationFrame(() => endRef.current?.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'end' }));
    return () => cancelAnimationFrame(frame);
  }, [answered, runId, submitted.runId]);
  function fill(value: string) { setText(value); composer.current?.focus(); }
  async function showEarlier() {
    if (earlierInFlight.current || !earlierCursor) return;
    earlierInFlight.current = true; setEarlierBusy(true); setEarlierError(false);
    try {
      const page = await homeConversationClient.transcript(undefined, earlierCursor);
      if (!current()) return;
      setEarlier(held => ({ messages: [...page.messages, ...(held?.messages ?? [])], cursor: page.earlier, anchor: held ? held.anchor : newestStart }));
    } catch { if (current()) setEarlierError(true); }
    finally { earlierInFlight.current = false; if (current()) setEarlierBusy(false); }
  }

  async function transmit(request: Attempt) {
    if (inFlight.current) return;
    inFlight.current = true; setSending(true); setError(''); setBusyNotice(false);
    try {
      const admitted = await homeConversationClient.start(request);
      if (!current()) return;
      if (typeof admitted.run_id !== 'string' || !admitted.run_id) throw new Error('Unconfirmed admission');
      attempt.current = null;
      rememberSent(`home:${admitted.run_id}`, request.input);
      setSubmitted({ runId: admitted.run_id, text: request.input });
      setText(value => value === request.input ? '' : value);
      setFollowed(admitted.run_id);
    } catch (reason) {
      if (!current()) return;
      if (reason instanceof SessionBusyError || (reason instanceof ApiFixError && reason.status === 409)) {
        // A definite refusal: nothing was taken, so the draft stays and the next send is a new submit. Follow the run that holds the conversation.
        attempt.current = null; setBusyNotice(true);
        if (reason instanceof SessionBusyError) { setFollowed(reason.conflict.active_run_id); setSubmitted({ runId: '', text: '' }); }
      } else if (isAuthFailure(reason)) {
        attempt.current = null; setError('signin');
      } else if (reason instanceof ApiFixError && REFUSED.includes(reason.status)) {
        attempt.current = null; setError('refused');
      } else setError('start');   // outcome unknown: Retry sends the same input with the same request key
    } finally { inFlight.current = false; if (current()) setSending(false); }
  }
  function send(override?: string) {
    if (inFlight.current) return;
    if (attempt.current) { void transmit(attempt.current); return; }
    const input = override ?? text;
    if (!input.trim() || running) return;
    // An interrupted run does not hold the conversation: a new message supersedes it (the host allows that for an interrupted run only).
    const request: Attempt = { input, request_key: crypto.randomUUID(), ...(turnStatus === 'interrupted' ? { supersede: true } : {}) };
    attempt.current = request;
    void transmit(request);
  }
  function settled(result: WorkspaceRunResult) {
    if (result.run_id !== runId || !isTerminal(result.status)) return;
    setBusyNotice(false); void history.refetch();
  }
  /** M4: "send the same message again" after a failed turn: the last thing the person said, as a new submit with a new key. */
  function tryAgain() {
    const said = [...messages].reverse().find(message => message.who === 'you' && message.id.startsWith(`${runId}:`))?.text ?? sentText;
    if (said.trim() && !running) send(said);
  }

  return <section className="agent-home brain-home" aria-label="Agent Home" data-conversing={conversing || undefined}>
    <div className="home-main">
      <div className="brain-hero-head">
        <AgentAvatar size={conversing ? 40 : 56} label="" />
        <header><h1>{t('home.hero')}</h1>{!conversing && <p className="ui-secondary">{t('homeChat.intro')}</p>}</header>
      </div>
      {signInShown && <div className="home-signin"><SignInToSend /></div>}
      {waiting !== null && waiting > 0 && <p className="home-waiting"><span className="home-waiting-dot" aria-hidden="true" />
        <span>{waiting === 1 ? t('home.inboxOne') : t('home.inboxMany', { n: waiting })}</span><Link to="/inbox">{t('home.waiting.open')}</Link></p>}
      {oldAvailable && <Button variant="quiet" className="brain-earlier brain-earlier--fold" onClick={() => setOldShown(true)}>{t('homeChat.earlierTalk')}</Button>}
      {conversing && <div className="brain-thread" role="log" aria-label={t('homeChat.conversation')}>
        {earlierCursor && <Button variant="quiet" className="brain-earlier" disabled={earlierBusy} aria-busy={earlierBusy || undefined}
          onClick={() => void showEarlier()}>{t('homeChat.earlier')}</Button>}
        {earlierError && <p role="alert" className="brain-hint">{t('homeChat.earlier.failed')}</p>}
        {history.isLoading && <Loader label={t('studio.loadingConversation')} />}
        {history.isError && <ErrorState title={t('studio.conversationUnavailable')} description={t('studio.conversationUnavailableText')}>
          <Button onClick={() => void history.refetch()}>{t('studio.retryConversation')}</Button></ErrorState>}
        {messages.map(message => message.questionCard
          ? <HomeQuestion key={message.id} answer={message.questionCard.answer} open={!message.questionCard.reply} />
          : message.actions ? <BrainActionCards key={message.id} cards={message.actions} messageId={message.id} build={build} />
          : message.text ? <Message key={message.id} who={message.who} text={message.text} /> : null)}
        {pendingSent && <Message who="you" text={sentText} />}
        {runId && <HomeTurn key={runId} runId={runId} onSettled={settled} onStatus={setTurnStatus} onTryAgain={tryAgain}
          canonicalTexts={messages.filter(message => message.who === 'designer' && message.id.startsWith(`${runId}:`)).map(message => message.text)}
          questionSaved={messages.some(message => message.questionCard && message.id.startsWith(`${runId}:`))} />}
        <div ref={endRef} className="brain-end" />
      </div>}
      {busyNotice && <p className="brain-busy" role="status"><strong>{t('homeChat.busy.title')}</strong> {t('homeChat.busy.text')}</p>}
      {error === 'start' && <ErrorState title={t('home.startUnknown.title')} description={t('home.startUnknown.text')}>
        <Button disabled={sending} onClick={() => send()}>{t('home.retry')}</Button></ErrorState>}
      {error === 'refused' && <ErrorState title={t('homeChat.refused.title')} description={t('homeChat.refused.text')} />}
      <div className="brain-dock" ref={dock}>
        <Card className="home-composer" aria-label={t('homeChat.label')}>
          <form onSubmit={event => { event.preventDefault(); send(); }}>
            <label htmlFor="brain-question">{t('homeChat.label')}</label>
            {/* Design kit v2 brain chat box: talking to the designer, so the aura light travels round the box (the screen's one aura). */}
            <div className="beam home-beam" data-state={sending || running ? 'thinking' : undefined}><div className="beam-inner">
              <textarea id="brain-question" ref={composer} value={text} placeholder={t('homeChat.placeholder')}
                onChange={event => setText(event.target.value)} onKeyDown={event => {
                  if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); send(); }
                }} />
              {/* Three examples inside the empty box: each fills it and never sends. */}
              {!text.trim() && !conversing && <div className="home-examples" role="group" aria-label={t('home.examples')}>
                {EXAMPLES.map(name => <button key={name} type="button" className="home-example"
                  onClick={() => fill(t(`home.template.${name}Text` as MessageKey))}>{t(`home.template.${name}` as MessageKey)}</button>)}
              </div>}
            </div></div>
            <div className="home-composer-foot">
              <CreditsChip />
              <Button type="submit" variant="ai" className="bm-hover" aria-busy={sending || undefined}
                disabled={sending || running || (!attempt.current && !text.trim())}><BrandMark size={16} mono state={sending || running ? 'thinking' : 'static'} aria-hidden="true" />{sending || running ? t('homeChat.asking') : t('homeChat.ask')}</Button>
            </div>
          </form>
        </Card>
      </div>
      {!conversing && <HomeDigest />}
    </div>
    <HomeAgentList agents={agents} build={build} signedOut={signedOut} signInShown={signInShown} />
  </section>;
}

const PAGE_AGENTS = 20;

/** The agents beside the box (below the digest on a phone, as a row that scrolls sideways): one living card per agent, a draft included.
 * Each card's one fact and its "needs you" mark come from platform reads: the digest's conversations this week for a live agent, and
 * `GET …/next`'s `open_cards` for the shown agents. While a card's brief waits for a chosen agent (`build.recovering`, a creation
 * whose outcome is unknown), every agent stays on screen with "Send this message to". Re-score 2026-12-02, item 4: there is one way to
 * start, the box (the brain's card makes the agent); the old "New agent" tile, which only put the cursor in the box, is gone. */
function HomeAgentList({ agents, build, signedOut, signInShown }: {
  agents: UseQueryResult<AgentHome>; build: StartBuild; signedOut: boolean; signInShown: boolean;
}) {
  const t = useText();
  const num = useNumber();   // slice 13: the count in the page's digits
  const revision = useApiAuthRevision();
  const [showAll, setShowAll] = useState(false);
  const [limit, setLimit] = useState(PAGE_AGENTS);
  const [query, setQuery] = useState('');
  const ready = agents.isSuccess && !agents.isFetching;
  const list = agents.data?.agents ?? [];
  const recovering = build.recovering;
  const needle = query.trim().toLocaleLowerCase();
  const filtered = needle && !recovering ? list.filter(agent => agent.name.toLocaleLowerCase().includes(needle)) : list;
  const expanded = showAll || Boolean(needle);
  const visible = recovering ? list : expanded ? filtered.slice(0, limit) : filtered.slice(0, SHOWN_AGENTS);
  const hasMore = !recovering && expanded && filtered.length > visible.length;
  const digest = useQuery({ queryKey: ['home-digest', revision], retry: false, staleTime: 30_000, enabled: agents.isSuccess && list.length > 0,
    queryFn: ({ signal }) => homeClient.digest('this_week', signal) });
  const weekly = new Map((digest.data?.agents ?? []).filter(agent => agent.state === 'measured' && agent.numbers)
    .map(agent => [agent.workspace_id, agent.numbers!.conversations]));
  const asked = visible.slice(0, SHOWN_AGENTS).filter(agent => agent.status !== 'unavailable');
  const next = useQueries({ queries: asked.map(agent => ({ queryKey: ['agent-next', revision, agent.workspace_id], retry: false, staleTime: 30_000,
    queryFn: ({ signal }: { signal: AbortSignal }) => readNext(agent.workspace_id, signal) })) });
  const openOf = new Map(asked.map((agent, index) => [agent.workspace_id, next[index]?.data?.open_cards?.[0] ?? null]));
  return <aside className="home-agents" aria-label="Your agents">
    <div className="home-agents-head"><h2>{t('home.list')}</h2>{agents.isSuccess && <span className="home-agents-count nums"
      aria-label={t('home.count', { n: list.length })}>{num(list.length)}</span>}
      {list.length > SHOWN_AGENTS && !recovering && <Link className="ui-button ui-button--quiet" to="/agents">{t('home.openDirectory')}</Link>}
      {list.length > SHOWN_AGENTS && !recovering && <Button variant="quiet" aria-expanded={showAll} onClick={() => { setShowAll(!showAll); setLimit(PAGE_AGENTS); }}>{showAll ? t('home.showFewer') : t('home.seeAll', { n: list.length })}</Button>}</div>
    {agents.isSuccess && list.length > SHOWN_AGENTS && !recovering && <input type="search" className="home-agent-filter" dir="auto"
      aria-label={t('home.filter')} placeholder={t('home.filter')} value={query}
      onChange={event => { setQuery(event.target.value); setLimit(PAGE_AGENTS); }} />}
    {agents.isLoading && <Loader label="Getting your agents" />}
    {agents.isError && (signedOut
      ? (signInShown ? <EmptyState icon={Bot} title={t('home.signedOut')} /> : <SignInNeeded title={t('home.unavailable')} signedOut={t('home.signedOut')} />)
      : <ErrorState title={t('home.unavailable')} description={t('home.unavailable.text')}>
        <Button onClick={() => { void agents.refetch(); }}>{t('home.reload')}</Button></ErrorState>)}
    {agents.isSuccess && agents.data?.copy_enabled && <CopyOffers />}
    {agents.isSuccess && list.length === 0 && <EmptyState icon={Bot} title={t('home.empty')} description={t('homeChat.empty.text')} />}
    {agents.isSuccess && <div className="home-agent-grid">{visible.map(agent => <AgentHomeCard key={agent.workspace_id}
      agent={agent} copyEnabled={Boolean(agents.data.copy_enabled)} onRefresh={async () => { await agents.refetch(); }}
      weekly={weekly.get(agent.workspace_id) ?? null} needs={openOf.get(agent.workspace_id) ?? null}>
      {recovering && <Button disabled={!ready || build.busyKey !== ''} onClick={() => build.recover(agent.workspace_id)}>{t('home.sendTo')} <bdi dir="auto">{agent.name}</bdi></Button>}
    </AgentHomeCard>)}
    </div>}
    {hasMore && <Button variant="quiet" className="home-agents-more" onClick={() => setLimit(n => n + PAGE_AGENTS)}>{t('home.showMore')}</Button>}
  </aside>;
}

function Message({ who, text }: { who: 'you' | 'designer'; text: string }) {
  const t = useText();
  return <Card className={`brain-msg brain-msg--${who === 'you' ? 'you' : 'brain'}`} aria-label={who === 'you' ? 'Your message' : 'Brain message'}>
    <p className="brain-who">{who === 'you' ? t('studio.you') : t('studio.brain')}</p><StreamingMarkdown text={text} />
  </Card>;
}

/** Review fix 1: the brain asked at the workspace home. Its words and choices are shown as its message; the person answers by typing in
 * the box below (`open` while nothing was said after it). No choice is a button and nothing here sends. */
function HomeQuestion({ answer, open }: { answer: QuestionAnswer; open: boolean }) {
  const t = useText();
  return <Card className="brain-msg brain-msg--brain" aria-label="Brain message">
    <p className="brain-who">{t('studio.brain')}</p>
    {answer.questions.map((question, index) => <div key={`q${index}`} className="brain-question">
      <StreamingMarkdown text={question.question} />
      {question.choices && question.choices.length > 0 && <ul className="brain-choices">
        {question.choices.map((choice, choiceIndex) => <li key={`q${index}-c${choiceIndex}`} dir="auto">
          {choiceLabel(choice, choiceIndex, question.choices!.length, t('questions.recommended'))}</li>)}
      </ul>}
    </div>)}
    {open && <p className="brain-hint">{t('homeChat.answerBelow')}</p>}
  </Card>;
}

/** A completed run's work recommendation (`recommend_work`: data only, never authority). */
const recommendsWork = (output: unknown) => output !== null && typeof output === 'object' && !Array.isArray(output)
  && typeof (output as Record<string, unknown>).required_capability === 'string';

/** The run on screen: its steps, its words as they arrive, its outcome. The saved words (already a message above) are never shown twice. */
function HomeTurn({ runId, onSettled, onStatus, onTryAgain, canonicalTexts, questionSaved }: {
  runId: string; onSettled: (result: WorkspaceRunResult) => void; onStatus: (status: string) => void; onTryAgain: () => void; canonicalTexts: string[];
  questionSaved: boolean;
}) {
  const t = useText();
  const view = useKernelRun('', runId, homeConversationClient.result);
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState('');
  const stoppingRef = useRef(false);
  const settledRef = useRef('');
  const settle = useRef(onSettled); settle.current = onSettled;
  const status = useRef(onStatus); status.current = onStatus;
  useEffect(() => { status.current(view.result?.status ?? ''); }, [view.result?.status]);
  useEffect(() => {
    if (view.result && isTerminal(view.result.status) && settledRef.current !== runId) { settledRef.current = runId; settle.current(view.result); }
  }, [view.result, runId]);
  async function stop() {
    if (stoppingRef.current) return;
    stoppingRef.current = true; setStopping(true); setStopError('');
    try { await kernelRunClient.cancel(runId); view.refresh(); }
    catch { setStopping(false); setStopError(t('studio.stopUnconfirmed')); }
    finally { stoppingRef.current = false; }
  }
  if (view.loading) return <Loader label={t('studio.loadingTurn')} />;
  if (!view.result) return <ErrorState title={t('studio.turnUnavailable')} description={t('studio.turnUnavailableText')}>
    <Button onClick={view.retry}>{t('studio.retryTurn')}</Button></ErrorState>;
  const data = view.result;
  const outcome = runOutcome(data.status, { output: data.output, partial: data.partial, reason: data.limit_reason,
    unresolvedOperations: data.unresolved_operations, source: 'result_get' });
  const live = unsavedText(view.text, canonicalTexts);
  const unsavedFinal = typeof outcome.content === 'string' ? unsavedText(outcome.content, canonicalTexts) : '';
  const idle = data.status === 'interrupted';
  if (data.status === 'completed' && !view.error) {
    // The turn ended in a question: shown from the saved conversation once it has it, from the run's result until then.
    const asked = data.output !== null && typeof data.output === 'object' ? questionAnswer((data.output as Record<string, unknown>).questions) : null;
    if (asked) return questionSaved ? null : <HomeQuestion answer={asked} open />;
    if (recommendsWork(data.output)) return <Card className="brain-msg brain-msg--brain" aria-label="Brain message">
      <p className="brain-who">{t('studio.brain')}</p>
      <p className="brain-work">{t('homeChat.needsBuild')}</p>
    </Card>;
  }
  // A finished turn whose words are already a saved message has nothing more to say.
  if (outcome.terminal && data.status === 'completed' && !unsavedFinal && !view.error) return null;
  return <Card className="brain-msg brain-msg--brain" aria-label="Brain response">
    <p className="brain-who">{t('studio.brain')}</p>
    {!idle && (!outcome.terminal || view.tools.length > 0) && <RunActivity brain tools={view.tools} status={data.status}
      connected={view.connection === 'open'} checking={view.checking} waiting={false} headStartMs={view.headStartMs} />}
    {(outcome.terminal || !['admitted', 'running', 'waiting_approval'].includes(data.status))
      && <p role="status" className="brain-status"><span>{statusWords(t, data.status, data.limit_reason, outcome.text)}</span> {outcome.saved && <SavedBadge status={data.status} />}</p>}
    <RunOutcomeNotice runId={runId} status={data.status} failure={view.failure} reason={view.failureReason} onTryAgain={onTryAgain} onResumed={view.retry} />
    {view.error && <ErrorState title={t('studio.savedUnavailable')}>
      <Button onClick={view.refresh}>{t('studio.retryTurn')}</Button></ErrorState>}
    {view.connection === 'lost' && !outcome.terminal && !idle && <ErrorState title={t('studio.connectionLost')}>
      <Button onClick={view.retry}>{t('studio.retryConnection')}</Button></ErrorState>}
    {live && !outcome.terminal && <StreamingMarkdown text={live} />}
    {unsavedFinal && <StreamingMarkdown text={unsavedFinal} />}
    {!outcome.terminal && !idle && <Button variant="danger" disabled={stopping || view.stopping} onClick={() => void stop()}>{stopping || view.stopping ? t('run.stopping') : t('run.stop')}</Button>}
    {stopError && <ErrorState title={stopError} />}
  </Card>;
}

/** Slice 7: the old build page's address. Home with the same query: only `?brief=` and `?template=` are kept, and they only fill the
 * box (nothing is created or sent). */
export function NewAgentRedirect() {
  const [search] = useSearchParams();
  const kept = new URLSearchParams();
  for (const name of ['brief', 'template']) { const value = search.get(name); if (value) kept.set(name, value); }
  const query = kept.toString();
  return <Navigate to={query ? `/?${query}` : '/'} replace />;
}
