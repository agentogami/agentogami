import { useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api, ApiFixError, requestJson } from '../api/client';
import { notifyBlueprintChanged } from '../api/blueprintClient';
import { refreshBuildApproval } from '../api/buildCardClient';
import { useLanguage, useScopeAttributes, useText, type MessageKey } from '../i18n';
import { friendlyModel } from './modelName';
import type { AudienceValue, BuildCardView, BuildCheck, BuildChoice, BuildTool, NeedCoverage, ProfileValue } from './buildCardFields';
import { BuildChoiceGroup, type ChoiceKind } from './BuildChoiceGroup';
import { BuildChanges } from './BuildChanges';
import { gradedCounts, restLine } from './gradedCounts';
import { useNumber } from './hostPhrases';
import { withParts } from './ui/withParts';
import { shownConnections } from './connectionNames';
import { humanised, toolWords } from './toolWords';
import { Button } from './ui/primitives';
import type { NamedQueryRow } from './approvalPresentation';
import './BuildCard.css';
import '../chat/bidi.css';

const CONTACT_LINES = { phone: 'buildcard.assumed.phone', email: 'buildcard.assumed.email', web: 'buildcard.assumed.web' } as const;

/** Whose words the card shows: an option he picked, his own sentence, or what the Brain made of it. */
const whoseWords = (part: { ownWords: boolean; chose: boolean }, typed: MessageKey = 'buildcard.visitorDocs.words'): MessageKey =>
  !part.ownWords ? 'buildcard.words.understood' : part.chose ? 'buildcard.words.chose' : typed;

/** The part of GET /api/account/day-limit the card reads: the most this account may spend today, in micro-units. */
type DayLimitRead = { day_allowance?: { amount: number; currency: string } | null };

/**  / the one build card. In plain words it shows what the agent is for, who it serves, what it does alone
 * and what waits for a person, which sources and connections it uses (by name), and the self-test spending limit. The
 * client changes who it serves or what it does alone here; each change goes through the existing build-choice routes
 * (`PUT .../composition/audience` and `.../profile`, the human's choice and nobody else's), and the card is then read
 * again, because the approval is bound to the choice. Approving is the approval card's own decision call, not this file's.
 *
 * RF-21: the card also says whether the designer may fix its instructions and retest by itself (the autopilot window, off by default: offered, never automatic)
 * and lets the client turn it off or on before approving (`PUT .../composition/autopilot`, then the card is read again).
 *
 * Display only. Nothing here is typed by the client except the choice, and nothing is shown that the host did not send. */
export type BuildCardState = 'idle' | 'saving' | 'saved';

type Kind = ChoiceKind | 'autopilot';


export function BuildCard({ card, model, queries, onState, onChanged }: {
  card: BuildCardView; model?: string; queries: NamedQueryRow[];
  /** Reports whether a choice is being saved or saved and waiting for the card to be read again. */
  onState: (state: BuildCardState) => void;
  /** Reads the approval again (the choice changes the approval's digest, so the card is a new one). */
  onChanged: () => void;
}) {
  const t = useText();
  const num = useNumber();
  const { language } = useLanguage();
  const scope = useScopeAttributes();
  const [saved, setSaved] = useState<{ audience?: BuildChoice<AudienceValue>; profile?: BuildChoice<ProfileValue>;
    autopilot?: NonNullable<BuildCardView['autopilot']> }>({});
  const [saving, setSaving] = useState<Kind | null>(null);
  // The option the client pressed, shown while the host answers; the host's answer is what stays.
  const [pressed, setPressed] = useState<{ kind: Kind; value: string } | null>(null);
  const [error, setError] = useState('');
  const inFlight = useRef(false);

  async function choose(kind: Kind, value: string, revision: number) {
    if (inFlight.current || card.workspaceId === null) return;
    inFlight.current = true; setSaving(kind); setPressed({ kind, value }); setError(''); onState('saving');
    let savedChoice = false;
    try {
      if (kind === 'autopilot') {
        // RF-21: the window is part of what the approval binds, so turning it off (or on) prepares the card again, like a choice
        const record = await api.setWorkspaceBuildAutopilot(card.workspaceId, { autopilot: value as 'on' | 'off', expected_revision: revision });
        setSaved(old => ({ ...old, autopilot: { ...card.autopilot!, on: record.autopilot === 'on', revision: record.revision } }));
      } else if (kind === 'audience') {
        const record = await api.setWorkspaceBuildAudience(card.workspaceId, { audience: value as AudienceValue, expected_revision: revision });
        setSaved(old => ({ ...old, audience: { ...(card.audience!), value: record.audience, revision: record.revision, isDefault: false,
          neededByDesign: false, needsClientChoice: false } }));
      } else {
        const record = await api.setWorkspaceBuildProfile(card.workspaceId, { profile: value as 'assist' | 'act', expected_revision: revision });
        setSaved(old => ({ ...old, profile: { ...(card.profile!), value: record.profile, revision: record.revision, isDefault: false,
          neededByDesign: false } }));
      }
      savedChoice = true;
      notifyBlueprintChanged();
      // The approval is bound to the old choice: the host prepares the same approval again at the next revision (the old
      // revision is then refused), and the approvals are read again so this card is replaced by the current one.
      await refreshBuildApproval(card.workspaceId);
      onState('saved'); onChanged();
    } catch (reason) {
      // A saved choice with a card that could not be prepared again stays held: approving the old card would be refused.
      if (savedChoice) { onState('saved'); onChanged(); }
      else onState('idle');
      const status = reason instanceof ApiFixError ? reason.status : 0;
      setError(t(savedChoice ? (status === 404 ? 'buildcard.refresh.none' : status === 409 ? 'buildcard.refresh.conflict' : 'buildcard.refresh.failed')
        : (status === 409 ? 'buildcard.stale' : `buildcard.failed.${kind}`) as MessageKey));
    } finally { inFlight.current = false; setSaving(null); setPressed(null); }
  }

  const audience = card.audience && { ...card.audience, ...saved.audience };
  const profile = card.profile && { ...card.profile, ...saved.profile };
  const autopilot = card.autopilot && { ...card.autopilot, ...saved.autopilot };
  const origin = autopilot?.origin;
  const measured = origin && origin.passed !== null && origin.of !== null ? gradedCounts(origin.passed, origin.of, origin.failed, origin.couldNotRun) : null;
  const group = (kind: ChoiceKind, current: BuildChoice<string> | null | undefined) => current && <BuildChoiceGroup kind={kind} current={current}
    offered={card.workspaceId !== null && current.revision !== null && current.allowed.length > 1} busy={saving !== null}
    pressed={pressed?.kind === kind ? pressed.value : null} onChoose={value => { void choose(kind, value, current.revision!); }} />;
  // R7b: under the knowledge names, one small line: how many documents it reads and which reading tools it gets (no line for an agent approved before)
  const tools = card.knowledgeTools && t(`buildcard.knowledge.${card.knowledgeTools.tier}.${card.knowledgeTools.documents === 1 ? 'one' : 'other'}`,
    { documents: card.knowledgeTools.documents, count: card.knowledgeTools.documents });   // `count`: the language's plural category
  const sorted = (list: string[]) => [...list].sort((a, b) => a.localeCompare(b, language, { sensitivity: 'base', numeric: true }));
  const items = (list: string[], ids = new Map<string, string | null>()) => <ul>{sorted(list).map(name =>
    <li key={name} translate="no" dir="auto" className="bidi-auto" title={ids.get(name) ?? undefined}>{name}</li>)}</ul>;
  // a tool is said by its name, never its id, in every part of the card
  const tool = (id: string) => toolWords(id, card.toolNames);
  const toolsOf = (list: string[]) => list.map(tool).join(', ');
  // a connected server: its name with the address it stands for (two servers may share a name), and under it which of its tools run without asking and which ask
  const toolLine = (key: 'runs' | 'asks', list: string[]) => list.length > 0
    && <span className="build-help">{t(`buildcard.tools.${key}`)}{' '}<span translate="no" dir="auto" className="bidi-auto">{toolsOf(list)}</span></span>;
  const connected = (list: string[], ids: Map<string, string | null>) => <ul>{sorted(list).map(name => {
    const tools = Object.hasOwn(card.connectionTools, name) ? card.connectionTools[name] : null;
    return <li key={name}><span translate="no" dir="auto" className="bidi-auto" title={ids.get(name) ?? undefined}>{name}</span>
      {tools?.host && <span className="build-help"><span translate="no" dir="ltr" className="bidi-auto">{tools.host}</span></span>}
      {tools && <>{toolLine('runs', tools.runs)}{card.actions === null && toolLine('asks', tools.asks)}</>}</li>; })}</ul>;
  const connectionWords = { madeTool: t('buildcard.madeTool'), connected: t('buildcard.connectedService') };
  // with pinned documents, the knowledge reads as two short lists: always in front of the agent, and searched when needed
  const pinned = card.pinnedKnowledge && card.pinnedKnowledge.length ? card.pinnedKnowledge : null;
  const search = card.knowledgeSearch;
  const searched = pinned && card.knowledgeSources ? card.knowledgeSources.filter(name => !pinned.includes(name)) : null;
  const names = (key: 'knowledge' | 'connections', given: string[] | null) => {
    const connections = given && key === 'connections' ? shownConnections(given, connectionWords, card.connectionNames) : null;
    const list = connections ? connections.map(item => item.name) : given;
    const ids = new Map(connections?.map(item => [item.name, item.id]));
    return list && <section className="build-part" aria-label={t(`buildcard.${key}`)}>
    <h4>{t(`buildcard.${key}`)}</h4>
    {key === 'knowledge' && pinned ? <>
      <p className="build-help">{t('buildcard.knowledge.pinned')}</p>{items(pinned)}
      {searched && searched.length > 0 && <><p className="build-help">{t('buildcard.knowledge.searched')}</p>{items(searched)}</>}
    </> : list.length ? (connections ? connected(list, ids) : items(list, ids)) : <p>{t('buildcard.none')}</p>}
    {key === 'knowledge' && tools && <p className="build-help">{tools}</p>}
    {/* which was chosen (carried whole or searched) and why; in the manifest this approval binds */}
    {key === 'knowledge' && search && (search.reason === 'chosen'
      ? <p className="build-help">{t('buildcard.knowledge.chosenSearch')}{' '}
          <span translate="no" dir="auto" className="bidi-auto">{search.why}</span></p>
      : <p className="build-help">{t(search.reason === 'default' ? 'buildcard.knowledge.byDefault' : 'buildcard.knowledge.tooLong')}</p>)}
  </section>; };
  // The host's own words for the cap ("USD 1.00") when it sends them; else the amount in the language's own money format.
  const cap = card.selfTestCap;
  const capMoney = cap && (cap.display ?? (cap.amount === null ? null
    : new Intl.NumberFormat(scope.lang ?? 'en', { style: 'currency', currency: cap.currency }).format(Number(cap.amount))));
  // Production 2026-12-11: a self-test cap above what this account may spend today can never be reached today; the card shows the
  // smaller of the two, both read from the server (the card's cap; GET /api/account/day-limit `day_allowance`, micro-units)
  const day = useQuery({ queryKey: ['day-limit'], retry: false, staleTime: 0, enabled: cap !== null,
    queryFn: ({ signal }) => requestJson<DayLimitRead>('/api/account/day-limit', { signal, cache: 'no-store' }) }).data?.day_allowance;
  const dayLower = !!(day && cap && cap.amount !== null && day.currency === cap.currency
    && day.amount < Math.round(Number(cap.amount) * 1_000_000));
  const dayMoney = dayLower && day ? `${day.currency} ${(day.amount / 1_000_000).toFixed(2)}` : null;
  const money = dayMoney ?? capMoney;

  // RF-06: how the draft covers each recorded need, as the host derived it. Only a live-data or action need with a tool the draft really
  // has reads "covered"; a behavior or knowledge need reads in neutral words (the designer's sorting alone never makes a green line).
  // A need that is not built is a plain line the client reads before approving; approving stays their choice.
  const needs = card.needsCoverage;
  const checked = needs !== null && needs.some(item => item.state !== 'not_classified');
  const needLine = (item: NonNullable<typeof needs>[number]) => {
    switch (item.state) {
      case 'covered': return t('buildcard.needs.covered', { by: toolsOf(item.coveredBy) });
      case 'by_instructions': return t('buildcard.needs.byInstructions');
      case 'from_documents': return t('buildcard.needs.fromDocuments', { docs: item.coveredBy.join(', ') });
      case 'not_built': return t('buildcard.needs.notBuilt');
      case 'not_linked': return t('buildcard.needs.notLinked', { tools: toolsOf(item.available) });
      default: return t('buildcard.needs.notClassified');
    }
  };
  const needClass = (state: NeedCoverage['state']) => state === 'not_built' || state === 'not_linked' ? 'build-need-gap'
    : state === 'not_classified' ? 'build-need-muted' : undefined;
  // what the platform's own try record says of each query, connector operation and custom tool (never what the brain says)
  const REASONS: Record<string, MessageKey> = { shared_database: 'buildcard.checks.reason.sharedDatabase',
    changes_data: 'buildcard.checks.reason.changesData', sends_email: 'buildcard.checks.reason.sendsEmail',
    checked_against_schema: 'buildcard.checks.reason.checkedAgainstSchema' };
  const checkLine = (item: BuildCheck) => {
    if (item.state === 'untried') return t('buildcard.checks.untried');
    if (item.state === 'cannot_run_here') return t('buildcard.checks.cannotRun', { reason: t(REASONS[item.reason ?? ''] ?? 'buildcard.checks.reason.other') });
    if (item.rows !== null) return t('buildcard.checks.tried', { fact: item.rows === 0 ? t('buildcard.checks.noRows')
      : item.tries ? t('buildcard.checks.someRows', { found: item.tries.withRows, tries: item.tries.all }) : t('buildcard.checks.rows', { rows: item.rows }) });
    if (item.status !== null) return t('buildcard.checks.tried', { fact: item.status >= 200 && item.status < 300 ? t('buildcard.checks.answered')
      : t('buildcard.checks.answeredError', { status: item.status }) });
    return t('buildcard.checks.tried', { fact: t('buildcard.checks.tests') });
  };
  // what the client approves of a custom tool: what it computes, its typed inputs and output, and its exact code's hash
  const toolDetails = (tool: BuildTool) => <div className="build-tool">
    {tool.purpose !== null && <span className="bidi-auto" translate="no" dir="auto">{tool.purpose}</span>}
    {tool.inputs.length > 0 && <span>{t('buildcard.tool.inputs')}{': '}<code dir="ltr" translate="no">
      {tool.inputs.map(input => `${input.name}: ${input.type}${input.required ? '' : '?'}`).join(', ')}</code></span>}
    {tool.returns !== null && <span>{t('buildcard.tool.returns')}{': '}<code dir="ltr" translate="no">{tool.returns}</code></span>}
    {tool.pure && <span>{t('buildcard.tool.pure')}</span>}
    {tool.codeHash !== null && <span>{t('buildcard.tool.code')}{': '}<code dir="ltr" translate="no" title={tool.codeHash}>
      {tool.codeHash.slice(7, 19)}</code></span>}
    <span className="build-help">{t('buildcard.tool.help')}</span>
  </div>;
  // an agent only the client's team uses has no visitors: its team's documents
  const documents = audience?.value === 'internal' ? 'buildcard.teamDocs' : 'buildcard.visitorDocs';
  const checks = card.checks, visitors = card.visitors;
  // one list for the client: the reads of an API, a database and a connected server, a server's with its name (they are all asked for the same way)
  const servers = sorted(Object.keys(card.connectionTools)).map(name => ({ name, ...card.connectionTools[name] }));
  const visitorsAsk = [...visitors?.public ?? [], ...servers.flatMap(server => (server.visitors ?? []).map(id => `${tool(id)} (${server.name})`))];
  const teamOnly = [...visitors?.team ?? [], ...servers.flatMap(server => server.visitors === null ? []
    : server.runs.filter(id => !server.visitors!.includes(id)).map(id => `${tool(id)} (${server.name})`))];
  const whoAsks = visitors !== null || visitorsAsk.length > 0 || teamOnly.length > 0;
  const plain = (words: string) => <strong translate="no" dir="auto" className="bidi-auto">{words}</strong>;
  // how each action that changes something runs, by the client's own answer: lines to read, never a switch
  const actions = card.actions, unanswered = (actions ?? []).filter(item => item.runs === 'unanswered' && !item.byServer).map(item => item.name).join(', ');
  // an action with the client's own answer to it, either way, or a word of its server: a line of its own
  const actionLine = (item: NonNullable<typeof actions>[number]) => <p key={item.name}>
    {withParts(item.runs === 'at_once' && item.limit ? t('buildcard.actions.atOnce.limit', { limit: item.limit.all, each: item.limit.each })
      : t(item.runs === 'at_once' ? 'buildcard.actions.atOnce' : item.runs === 'asks' ? 'buildcard.actions.asks' : 'buildcard.actions.unanswered'), { name: plain(item.name) })}
    {item.said && <>{' '}<span className="bidi-auto" translate="no" dir="auto">{item.ownWords && item.asked ? t(!item.answered ? 'buildcard.actions.saidAfter' : item.chose ? 'buildcard.actions.askedChose' : 'buildcard.actions.asked', { question: item.asked, words: item.said })
      : t(whoseWords(item), { words: item.said })}</span></>}
    {item.byServer && <>{' '}<strong>{t('buildcard.actions.byServer')}</strong></>}</p>;
  const anything = card.checks !== null || whoAsks || actions !== null || card.purpose !== null || card.assumed !== null || card.assumedContacts !== null || card.changes !== null || card.retires !== null || (needs !== null && needs.length > 0) || audience || profile || card.knowledgeSources !== null || card.connections !== null
    || card.selfTestCap !== null || card.selfTestRigour !== null || card.visitorDocuments !== null || card.autopilot !== null || card.perRunBudget !== null || card.perDayBudget !== null || model !== undefined || queries.length > 0;
  if (!anything) return <p>{t('buildcard.unavailable')}</p>;
  return <div className="build-card" {...scope}>
    {card.purpose !== null && <section className="build-part" aria-label={t('buildcard.purpose')}>
      <h4>{t('buildcard.purpose')}</h4>
      <p className="build-purpose bidi-auto" translate="no" dir="auto">{card.purpose}</p></section>}
    {/* what this rebuild changes, each part whole behind its own control; nothing for a first build */}
    {card.changes && <BuildChanges changes={card.changes}
      connections={list => shownConnections(list, connectionWords, card.connectionNames).map(item => item.name)} />}
    {/* the questions this approval also retires: one approval for a change of mind, so each is named with his words */}
    {card.retires && <section className="build-part" aria-label={t('buildcard.retires')}>
      <h4>{t('buildcard.retires')}</h4>
      {/* a question with a blank in it leaves for that reason, not for the new design */}
      <p>{t(card.retires.some(item => item.blank) ? 'buildcard.retires.leadAny' : 'buildcard.retires.lead', { n: card.retires.length })}</p>
      <ul>{card.retires.map((item, index) => <li key={index}>
        <strong translate="no" dir="auto" className="bidi-auto">{item.question}</strong>
        {item.quote && <>{' '}{t('buildcard.retires.from', { quote: item.quote })}</>}{item.blank && <>{' '}{t('buildcard.retires.blank')}</>}</li>)}</ul></section>}
    {/* the conditions the designer assumed, then the contacts the host found nobody had given; this approval binds both */}
    {(card.assumed || card.assumedContacts) && <section className="build-part" aria-label={t('buildcard.assumed')}>
      <h4>{t('buildcard.assumed')}</h4>
      <ul>{card.assumed?.map((line, index) => <li key={`${index}:${line}`} translate="no" dir="auto" className="bidi-auto">{line}</li>)}
        {card.assumedContacts?.map(item => <li key={`${item.kind}:${item.value}`}>
          {withParts(t(CONTACT_LINES[item.kind]), { contact: <bdi dir="ltr" translate="no">{item.value}</bdi> })}</li>)}</ul>
      <p className="build-help">{t('buildcard.assumed.help')}</p></section>}
    {group('audience', audience)}
    {audience?.needsClientChoice && <p role="status" className="build-help build-must">{t('buildcard.teamOnly')}</p>}
    {group('profile', profile)}
    {(card.knowledgeSources !== null || card.connections !== null) && <div className="build-pair">
      {names('knowledge', card.knowledgeSources)}
      {names('connections', card.connections)}
    </div>}
    {/* the client's own tags, which the agent picks from on each answer; written in Settings, never by the designer */}
    {card.conversationTags && <section className="build-part" aria-label={t('buildcard.tags')}>
      <h4>{t('buildcard.tags')}</h4>
      <ul>{card.conversationTags.map(tag => <li key={tag.label} dir="auto" className="bidi-auto">{tag.label}{tag.meaning ? ` — ${tag.meaning}` : ''}</li>)}</ul>
      <p className="build-help">{t('buildcard.tags.help')}</p></section>}
    {needs && !checked && <section className="build-part" aria-label={t('buildcard.needs')}>
      <h4>{t('buildcard.needs')}</h4><p className="build-help">{t('buildcard.needs.noneChecked')}</p></section>}
    {needs && checked && <section className="build-part" aria-label={t('buildcard.needs')}>
      <h4>{t('buildcard.needs')}</h4>
      <ul className="build-needs">{needs.map(item => <li key={item.id} className={needClass(item.state)}>
        <span translate="no" dir="auto" className="bidi-auto">{item.need}</span>{': '}
        <strong>{needLine(item)}</strong></li>)}</ul>
      <p className="build-help">{t('buildcard.needs.help')}</p></section>}
    {whoAsks && <section className="build-part" aria-label={t('buildcard.visitors')}>
      <h4>{t('buildcard.visitors')}</h4>
      {visitorsAsk.length > 0 && <p>{withParts(t('buildcard.visitors.public'), { names: plain(visitorsAsk.join(', ')) })}</p>}
      {visitors?.lookups.map((read, index) => <p key={index}>
        {withParts(t(read.by.length === 0 ? 'buildcard.visitors.lookup.open' : read.fields.length > 0 ? 'buildcard.visitors.lookup.fields' : 'buildcard.visitors.lookup.whole'),
          { name: plain(read.name), by: plain(read.by.join(' + ')), fields: plain(read.fields.join(', ')) })}
        {read.single && <>{' '}{t('buildcard.visitors.secondCheck')}</>}</p>)}
      {visitors && visitors.signed.length > 0 && <p>{withParts(t('buildcard.visitors.signed'), { names: plain(visitors.signed.join(', ')) })}</p>}
      {teamOnly.length > 0 && <p>{withParts(t('buildcard.visitors.team'), { names: plain(teamOnly.join(', ')) })}</p>}
      {teamOnly.length > 0 && <p>{t('buildcard.visitors.team.where')}</p>}
      {visitors?.shows.map(read => <p key={`shows:${read.name}`}>{withParts(t('buildcard.visitors.shows'), { name: plain(read.name), fields: plain(read.fields.join(', ')) })}</p>)}</section>}
    {actions && <section className="build-part" aria-label={t('buildcard.actions')}>
      <h4>{t('buildcard.actions')}</h4>
      {actions.filter(item => item.runs === 'at_once').map(actionLine)}
      {actions.filter(item => item.runs === 'asks').map(actionLine)}
      {unanswered && <p>{withParts(t('buildcard.actions.unanswered'), { name: plain(unanswered) })}</p>}
      {actions.filter(item => item.runs === 'unanswered' && item.byServer).map(actionLine)}</section>}
    {checks && <section className="build-part" aria-label={t('buildcard.checks')}>
      <h4>{t('buildcard.checks')}</h4>
      <ul className="build-needs">{checks.map(item => <li key={`${item.kind}:${item.name}:${item.operation ?? ''}`}
        className={item.state === 'untried' ? 'build-need-gap' : item.state === 'cannot_run_here' ? 'build-need-muted' : undefined}>
        <span translate="no" dir="auto" className="bidi-auto">{item.operation ? `${item.title ?? humanised(item.name)} · ${tool(item.operation)}` : tool(item.name)}</span>{': '}
        {checkLine(item)}{item.tool && toolDetails(item.tool)}</li>)}</ul>
      <p className="build-help">{t(actions?.some(item => item.runs === 'at_once') ? 'buildcard.checks.help.atOnce' : 'buildcard.checks.help')}</p></section>}
    {(money || card.perRunBudget || card.perDayBudget || model !== undefined) && <div className="build-tech-grid">
      {/* the cost first (what such a self-test usually costs, when known); the most it can cost only in the details, so the ceiling
          is never read as the price beside a cost of cents */}
      {money && <section className="build-part" aria-label={t('buildcard.selfTest')}>
        <h4>{t('buildcard.selfTest')}</h4>
        {card.selfTestUsual?.display ? <p><strong dir="auto" className="bidi-auto">{t('buildcard.selfTest.about', { usual: card.selfTestUsual.display })}</strong></p>
          : <p className="build-help">{t('buildcard.selfTest.help')}</p>}
        <details className="build-cap" aria-label={t('buildcard.cap')}>
          <summary>{t('buildcard.cap')}</summary>
          <p><strong dir="ltr" translate="no">{money}</strong></p>
          {dayMoney && <p className="build-help" data-limit="day">{t('buildcard.cap.today', { amount: dayMoney })}</p>}
          <p className="build-help">{t('buildcard.cap.help')}</p></details></section>}
      {card.perRunBudget && <section className="build-part" aria-label={t('buildcard.perRun')}>
        <h4>{t('buildcard.perRun')}</h4>
        <p><strong dir="ltr" translate="no">{card.perRunBudget.display}</strong></p><p className="build-help">{t('buildcard.perRun.help')}</p></section>}
      {/* a setting with a default (the server's own day limit) that the person can change by asking the designer */}
      {card.perDayBudget && <section className="build-part" aria-label={t('buildcard.perDay')}>
        <h4>{t('buildcard.perDay')}</h4>
        <p><strong dir="ltr" translate="no">{card.perDayBudget.display}</strong></p><p className="build-help">{t('buildcard.perDay.help')}</p></section>}
      {model !== undefined && <section className="build-part" aria-label={t('buildcard.model')}>
        <h4>{t('buildcard.model')}</h4><p className="break-words" dir="ltr" translate="no">{friendlyModel(model)}</p></section>}
    </div>}
    {autopilot && <section className="build-part build-tech-box" aria-label={t('buildcard.autopilot')}>
      <h4>{t('buildcard.autopilot')}</h4>
      <p>{autopilot.on && autopilot.rounds !== null ? t('buildcard.autopilot.on', { rounds: autopilot.rounds }) : t('buildcard.autopilot.off')}</p>
      <p className="build-help">{t('buildcard.autopilot.help')}</p>
      {autopilot.origin && <p>{autopilot.origin.measured && measured !== null && measured.graded > 0
        ? <>{t('buildcard.autopilot.origin.measured', { rounds: autopilot.origin.rounds, passed: measured.passed, of: measured.graded })}
          {measured.graded < autopilot.origin.of! && ` ${restLine(t, num, measured.notGraded, autopilot.origin.couldNotRun)}.`}</>
        : t('buildcard.autopilot.origin.unmeasured', { rounds: autopilot.origin.rounds })}</p>}
      {card.workspaceId !== null && <Button variant="secondary" disabled={saving !== null}
        onClick={() => { void choose('autopilot', autopilot.on ? 'off' : 'on', autopilot.revision); }}>
        {t(autopilot.on ? 'buildcard.autopilot.turnOff' : 'buildcard.autopilot.turnOn')}</Button>}
    </section>}
    {card.selfTestRigour && <section className="build-part" aria-label={t('buildcard.rigour')}>
      <h4>{t('buildcard.rigour')}</h4>
      <p>{t('buildcard.rigour.thorough')}</p>
      {card.selfTestRigour.fromWords && <p className="build-help bidi-auto" translate="no" dir="auto">{t(whoseWords(card.selfTestRigour, 'buildcard.rigour.words'), { words: card.selfTestRigour.fromWords })}</p>}</section>}
    {card.visitorDocuments && <section className="build-part" aria-label={t(documents)} data-part="visitor-documents">
      <h4>{t(documents)}</h4>
      <p>{t(`${documents}.on`)}</p>
      {card.visitorDocuments.fromWords && <p className="build-help bidi-auto" translate="no" dir="auto">{t(whoseWords(card.visitorDocuments), { words: card.visitorDocuments.fromWords })}</p>}</section>}
    {queries.length > 0 && <section className="build-part" aria-label={t('buildcard.queries.title')}>
      <h4>{t('buildcard.queries.title')}</h4>
      {queries.map(query => <div key={query.name + (query.tables ? ':free' : query.sql)}>
        <p>{withParts(t('buildcard.queries.item', { rows: query.rowCap,
          tenant: query.tenantColumn ? t('buildcard.queries.tenant', { column: query.tenantColumn }) : query.open ? t('buildcard.queries.open') : '' }), {
          name: <strong translate="no" dir="ltr">{tool(query.name)}</strong>, connection: <span translate="no" dir="ltr">{humanised(query.connection)}</span> })}</p>
        {query.visitor && <p>{withParts(t('buildcard.queries.visitor'), {
          parameter: <strong translate="no" dir="ltr">{query.visitor}</strong> })}</p>}
        {query.tables ? <>
          <p>{t('buildcard.queries.free')}</p>
          <ul className="build-needs">{query.tables.map(entry => <li key={entry.table} translate="no" dir="ltr">
            <strong>{entry.table}</strong>{': ' + entry.columns.join(', ')}</li>)}</ul>
          {/* shown exactly when the access carries the self-test marker, which is in its content hash: this approval covers it */}
          {query.selfTest && <p>{t('buildcard.queries.freeSelfTest')}</p>}</>
          : <><pre className="break-words approval-sql" translate="no" dir="ltr">{query.sql}</pre>
            {query.selfTest && <p>{t('buildcard.queries.savedSelfTest')}</p>}</>}
      </div>)}
      <p>{t('buildcard.queries.note')}</p>
    </section>}
    {saving !== null && <p role="status">{t('buildcard.saving')}</p>}
    {saving === null && !error && (saved.audience || saved.profile || saved.autopilot) && <p role="status">{t('buildcard.saved')}</p>}
    {error && <p role="alert">{error}</p>}
    <p className="build-help">{t(card.selfTestFollows ? 'buildcard.notice' : 'buildcard.noticeNoTest')}</p>
  </div>;
}
