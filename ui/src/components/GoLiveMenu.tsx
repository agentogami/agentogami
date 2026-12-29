import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { ChevronDown, ExternalLink, Rocket, X } from 'lucide-react';
import { teamChatPath } from '../api/goLiveClient';
import { useText, type MessageKey } from '../i18n';
import { GoLiveGives } from './cards/GoLiveCard';
import { useGoLive } from './cards/useGoLive';
import { shownAgentName } from '../hooks/agentName';
import { useLiveSlot, type LiveSlot } from '../hooks/useLiveSlot';
import { LiveReason } from './LiveReason';
import { LiveSlotNote } from './LiveSlotNote';
import { ReplacedDocuments } from './ReplacedDocuments';
import { SwitchNote } from './SwitchNote';
import { useHostText, useNumber } from './hostPhrases';
import { existsOf, goLiveHeader, saidWith, type HeaderGoLive, type Words } from './nextStep';
import { useAgentNext, useStripFacts } from './StatusStrip';
import { Button } from './ui/primitives';
import './GoLiveMenu.css';

const WAYS = [['chat', 'golive.menu.get.chat'], ['widget', 'golive.menu.get.widget'], ['api', 'golive.menu.get.api'], ['mcp', 'golive.menu.get.mcp']] as const;

/** The agent page header's one go-live control, on every tab, at the end of the identity row. Its label follows the true state, from the
 * strip's own read (`GET …/next`): "Review and go live" while a built version waits (who holds the live place, when the plan's
 * places are all taken), "Go live with version N" while a newer one waits beside the live
 * one, a quiet "Live" when nothing newer waits; while nothing is built there is none (the strip says "nothing is built yet"). It opens a small menu (a bottom sheet
 * on a phone): what is live, what is built and the one next click, then what going live gives and where to find it (Use your agent).
 *
 * Opening the menu reads and shows; it posts nothing. The one click in it is the Go live card's own action (useGoLive): the same requests,
 * bound to the same version hash, with the same public link sentence shown before it when the click carries that consent. */
export function GoLiveMenu({ workspaceId }: { workspaceId: string }) {
  const t = useText();
  const num = useNumber();
  const facts = useStripFacts(workspaceId);
  const read = useAgentNext(workspaceId).data !== undefined;
  const state = goLiveHeader(facts);
  const action = useGoLive(workspaceId, { enabled: facts.built !== null });
  // the plan's live agents all in use by other agents: the menu says so in place of a Go live the plan would refuse
  const slot = useLiveSlot(workspaceId);
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const box = useRef<HTMLDivElement>(null);
  const panelId = useId();
  const hintId = useId();
  const close = (focus = true) => { setOpen(false); if (focus) trigger.current?.focus(); };
  useEffect(() => {
    if (!open) return;
    // the focus goes in (the menu's own action, or its first control) once it is drawn
    const frame = requestAnimationFrame(() => (box.current?.querySelector<HTMLElement>('[data-autofocus]') ?? box.current)?.focus());
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return;
      event.preventDefault(); close();
    };
    const away = (event: PointerEvent) => {
      const target = event.target as Node;
      if (!box.current?.contains(target) && !trigger.current?.contains(target)) close(false);
    };
    document.addEventListener('keydown', onKey);
    document.addEventListener('pointerdown', away);
    return () => { cancelAnimationFrame(frame); document.removeEventListener('keydown', onKey); document.removeEventListener('pointerdown', away); };
  }, [open]);
  if (!read) return null;
  const say = (words: Words) => saidWith((key, vars) => t(key as MessageKey, vars), words);
  const root = `/workspaces/${encodeURIComponent(workspaceId)}/agent/`;
  // A first Go live with every live place taken would be refused: the control says who holds the place instead of offering it.
  const taken = state.kind === 'ready' && slot.full;
  const label = !taken ? triggerLabel(state, t, num) : slot.limit === 0 ? t('golive.menu.noPlace')
    : slot.holders.length === 1 ? t('golive.menu.usedBy', { name: shownAgentName(slot.holders[0].name, t) }) : t('golive.menu.placesFull');
  const short = taken ? (slot.limit === 0 ? null : t('golive.menu.placeShort'))
    : state.kind === 'newer' && state.version !== null ? t('golive.menu.goLiveShortN', { n: num(state.version) }) : null;

  // nothing is built yet: there is nothing to put live, and the strip under the name says so ("nothing is built yet"); the first screen
  // keeps its few buttons for the conversation
  if (state.kind === 'none') return null;

  // While the panel is open its own button is the one strong button on the screen.
  const tone = !open && ((state.kind === 'ready' && !taken) || state.kind === 'newer') ? 'primary' : state.kind === 'live' ? 'live' : 'quiet';
  const isLive = facts.live?.status === 'live';
  const liveNow = isLive || facts.live?.stillServing != null || facts.live?.earlier === true;   // an earlier version answers: its ways in work
  const builtFacts = facts.built ? existsOf({ ...facts, live: null }).slice(1) : [];
  // the timeline: what is live, what is built, and the one next click
  const liveLine = liveNow
    ? (n => n !== null ? t('golive.menu.liveN', { n: num(n) }) : t('golive.menu.liveBare'))(isLive ? facts.live!.version : facts.live!.stillServing ?? null)
    : t(facts.live?.status === 'stopping' || facts.live?.status === 'stopped' ? 'golive.menu.notLiveNow' : 'golive.menu.notLive');   // a stopped agent was live before: "now", not "yet"
  const sameAsLive = Boolean(facts.built && ((isLive && facts.live?.current) || facts.live?.again) && facts.built.clicked);
  const builtLine = !facts.built ? t('golive.menu.builtNone') : sameAsLive ? t('golive.menu.builtSame')
    : [facts.built.version !== null ? t('golive.menu.builtN', { n: num(facts.built.version) }) : t('golive.menu.builtBare'), ...builtFacts.map(say)].join(' · ');
  return <span className="golive-menu">
    <button type="button" ref={trigger} className={`ui-button golive-trigger golive-trigger--${tone} ${tone === 'primary' ? 'ui-button--primary' : 'ui-button--secondary'}`}
      aria-expanded={open} aria-controls={open ? panelId : undefined} aria-haspopup="dialog" onClick={() => setOpen(value => !value)}>
      {tone === 'live' ? <span className="golive-dot" aria-hidden="true" /> : <Rocket aria-hidden="true" strokeWidth={1.75} />}
      {short !== null
        // a phone shows the short words; the whole label stays the button's name
        ? <><span className="golive-label-long">{label}</span><span className="golive-label-short" aria-hidden="true">{short}</span></>
        : <span>{label}</span>}<ChevronDown aria-hidden="true" strokeWidth={1.75} className="golive-chevron" /></button>
    {open && <>
      <span className="golive-scrim" aria-hidden="true" onClick={() => close()} />
      <div ref={box} id={panelId} role="dialog" aria-label={t('golive.menu.title')} className="golive-pop" tabIndex={-1}>
        <div className="golive-pop-head"><h2>{t('golive.menu.title')}</h2>
          <Button variant="quiet" className="golive-close" aria-label={t('golive.menu.close')} onClick={() => close()}><X aria-hidden="true" strokeWidth={1.75} /></Button></div>
        <ol className="golive-steps">
          <Step done={liveNow} title={t('golive.menu.step.live')}>{liveLine}</Step>
          <Step done={Boolean(facts.built)} title={t('golive.menu.step.built')}>{builtLine}</Step>
          <Step next title={t('golive.menu.step.next')}><NextClick state={state} workspaceId={workspaceId} action={action} slot={slot} onLeave={() => close(false)} /></Step>
        </ol>
        <div className="golive-get">
          <h3>{t('golive.menu.get')}</h3>
          <ul aria-describedby={liveNow ? undefined : hintId}>{WAYS.map(([way, key]) => <li key={way}>{
            !liveNow ? <a role="link" aria-disabled="true" className="golive-way">{t(key)}</a>
            : way === 'chat' && facts.talk === 'public' && facts.chatUrl ? <a className="golive-way" href={facts.chatUrl} target="_blank" rel="noopener noreferrer" onClick={() => close(false)}>
              {t(key)}<ExternalLink aria-hidden="true" strokeWidth={1.75} /></a>
            : way === 'chat' && facts.talk === 'team' ? <Link className="golive-way" to={teamChatPath(workspaceId)} onClick={() => close(false)}>{t(key)}</Link>
            : <Link className="golive-way" to={`${root}use?how=${way}`} onClick={() => close(false)}>{t(key)}</Link>}</li>)}</ul>
          {!liveNow && <p id={hintId} className="golive-hint">{t('golive.menu.get.hint')}</p>}
        </div>
      </div>
    </>}
  </span>;
}

function Step({ title, done = false, next = false, children }: { title: string; done?: boolean; next?: boolean; children: ReactNode }) {
  return <li className="golive-step" data-done={done || undefined} data-next={next || undefined}>
    <span className="golive-step-mark" aria-hidden="true" />
    <div><p className="golive-step-title">{title}</p><div className="golive-step-body">{children}</div></div></li>;
}

function triggerLabel(state: HeaderGoLive, t: ReturnType<typeof useText>, num: ReturnType<typeof useNumber>): string {
  switch (state.kind) {
    case 'newer': return state.version !== null ? t('golive.menu.goLiveN', { n: num(state.version) }) : t('golive.menu.goLive');
    case 'live': return t('golive.menu.live');
    case 'going': return t(state.again ? 'golive.menu.live' : 'golive.menu.going');   // the live version is started again: it answers
    case 'requested': return t('golive.menu.requested');
    case 'failed': return !state.earlier ? t('golive.menu.failed') : state.again ? t('golive.menu.try') : state.version !== null ? t('golive.menu.tryN', { n: num(state.version) }) : t('golive.menu.try');
    case 'stopping': return t('live.status.stopping');
    case 'stopped': return t('golive.menu.stopped');
    // the control only opens the panel, whose own button starts it: it is named for that, never a second "Go live"
    case 'ready': return t('golive.menu.review');
    default: return t('golive.menu.goLive');
  }
}

/** The one next click, from the Go live card's own action and read: never a second implementation of it. */
function NextClick({ state, workspaceId, action, slot, onLeave }: {
  state: HeaderGoLive; workspaceId: string; action: ReturnType<typeof useGoLive>; slot: LiveSlot; onLeave: () => void;
}) {
  const t = useText();
  const num = useNumber();
  const host = useHostText();
  const { card, live, busy, error, linkNotice } = action;
  const errorLine = error ? <p role="alert" dir="auto" className="bidi-auto golive-error">{error}</p> : null;
  const refused = live.data?.route?.refused === true;
  if (state.kind === 'ready' || state.kind === 'newer') {
    // the click needs the version shown: until the review is read, the button waits
    if (!card?.spec) return <Button variant="primary" disabled aria-busy="true">{t('golive.menu.goLive')}</Button>;
    const ready = card.deliver.available || card.can_approve;
    if (refused) return <p role="status" dir="auto" className="bidi-auto">{t('live.route.refused')}</p>;
    // the click is recorded; the strip's read catches up in a moment
    if (card.deliver.clicked) return <p role="status">{t('strip.goingLive')}</p>;
    // a first Go live needs a live slot; a newer version of a live agent keeps its own
    if (state.kind === 'ready' && slot.full) return <LiveSlotNote slot={slot} onLeave={onLeave} />;
    if (!ready) return <Blocked reasons={[...new Set([...card.deliver.reasons, ...card.blockers].map(host.phrase))]} />;
    const approved = card.approval.approved;
    const n = state.version;
    const words = state.kind === 'newer'
      ? n !== null ? t(approved ? 'card.version.switchN' : 'card.version.approveSwitchN', { n: num(n) }) : t(approved ? 'card.version.switch' : 'card.version.approveSwitch')
      : t(approved ? 'review.goLive' : 'card.golive.approveAndGo');
    return <>
      {/* the same sentences the Go live card shows before the same click (the public link's notice is the consent the click carries) */}
      {state.kind === 'ready' && <GoLiveGives view={live.data} linkNotice={linkNotice} />}
      <ReplacedDocuments view={live.data} />
      <Button variant="primary" data-autofocus disabled={busy} aria-busy={busy || undefined} onClick={() => void action.goLive(card)}>
        <Rocket aria-hidden="true" strokeWidth={1.75} />{words}</Button>
      {errorLine}
    </>;
  }
  if (state.kind === 'failed' || state.kind === 'stopped') {
    const view = live.data;
    const startable = Boolean(view?.can_start && (view.status === 'failed' || view.status === 'stopped'));
    return <>
      {state.kind === 'failed' && state.earlier && view ? <><SwitchNote view={view} built={state.version} failure />{!view.refusal_code && !view.refusal_cause && <LiveReason view={view} />}</>
        : <p>{t(state.kind === 'failed' ? 'strip.couldNotStart' : 'strip.stopped')}</p>}
      {startable && !slot.full && <ReplacedDocuments view={view} />}
      {startable && slot.full ? <LiveSlotNote slot={slot} onLeave={onLeave} />
      : startable && view && <Button variant="primary" data-autofocus disabled={busy} aria-busy={busy || undefined} onClick={() => void action.restart(view)}>{t(state.kind === 'failed' && state.earlier ? 'card.golive.retry' : 'live.start')}</Button>}
      {errorLine}
    </>;
  }
  if (state.kind === 'going') return <><p role="status">{t(state.again === 'refresh' ? 'strip.refreshing' : state.again ? 'strip.restarting' : 'strip.goingLive')}</p><SwitchNote view={live.data} built={null} /></>;
  if (state.kind === 'stopping') return <p role="status">{t('strip.stopping')}</p>;
  if (state.kind === 'requested') return <p>{t('strip.requestedOff')}</p>;
  if (state.kind === 'blocked') return card ? <Blocked reasons={[...new Set([...card.deliver.reasons, ...card.blockers].map(host.phrase))]} /> : <p>{t('card.golive.notReady')}</p>;
  // live, nothing newer waits
  return <p>{t('golive.menu.next.live')} <Link to={`/workspaces/${encodeURIComponent(workspaceId)}/agent/design`} className="golive-inline-link">{t('golive.menu.next.talk')}</Link></p>;
}

function Blocked({ reasons }: { reasons: string[] }) {
  const t = useText();
  return <>
    <p>{t('card.golive.notReady')}</p>
    {reasons.length > 0 && <ul className="golive-reasons" aria-label={t('card.golive.why')}>{reasons.map(reason => <li key={reason} dir="auto" className="bidi-auto">{reason}</li>)}</ul>}
  </>;
}
