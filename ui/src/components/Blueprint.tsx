import { Circle, CircleAlert, CircleCheck, CircleDashed } from 'lucide-react';
import { useCallback, useContext, useEffect, useRef, useState } from 'react';
import { QueryClientContext, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { blueprintRefreshEvent, readBlueprint } from '../api/blueprintClient';
import { retryTransportOnce, subscribe } from '../api/client';
import type { Blueprint as BlueprintRecord, BlueprintTile } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useRunTools } from '../hooks/runTools';
import { useAfterBuildDecision } from '../hooks/afterBuildDecision';
import { Button, Card, ErrorState, Loader } from './ui/primitives';
import './Blueprint.css';
import '../chat/bidi.css';
import { useScopeAttributes, useText, type MessageKey } from '../i18n';
import { useHostText, useNumber } from './hostPhrases';
import { friendlyModelsIn } from './modelName';
import { useViewMode } from '../store/viewMode';
import { refreshUnnamedAgent } from '../hooks/agentName';

/** The self-test of a build that exists has no verified report yet: the Test stage then follows the host, so it is read again
 * every 3 s for the first two minutes of reads and every 15 s after (the review card's rule, D5), as well as on events. */
const selfTestPending = (data: BlueprintRecord | undefined): boolean => data !== undefined
  && data.steps.some(step => step.key === 'build' && step.state === 'verified')
  && !data.steps.some(step => step.key === 'test' && step.state === 'verified');

export function useBlueprint(workspaceId: string, settlement: string) {
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const queryKey = ['blueprint', revision, workspaceId] as const;
  const query = useQuery({ queryKey, retry: retryTransportOnce,
    queryFn: ({ signal }) => readBlueprint(workspaceId, signal),
    refetchInterval: current => selfTestPending(current.state.data) ? (current.state.dataUpdateCount < 40 ? 3000 : 15000) : false });
  // N1: a burst of events (a designer turn writes several files) is ONE read, made a moment after the last one. The read is not
  // cancelled and restarted by every event (three aborted requests in five seconds); an event that comes while a read is on its
  // way still asks for a newer one when the timer fires.
  const timer = useRef(0);
  const refresh = useCallback(() => {
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => {
      void cache.invalidateQueries({ queryKey: ['blueprint', revision, workspaceId] });
      refreshUnnamedAgent(cache, workspaceId);
    }, 250);
  }, [cache, workspaceId, revision]);
  useEffect(() => () => window.clearTimeout(timer.current), [refresh]);
  useEffect(() => {
    // The events that move a tile or a stage. `eval_report` and `status_changed` are what the host emits when a test report is
    // saved or a state moves on: the Test stage must follow them (N1), as the review card does.
    const close = subscribe(`/api/workspaces/${encodeURIComponent(workspaceId)}/events`,
      ['file_changed', 'proposal', 'stale', 'gate_update', 'dirty_cascade', 'agent_built', 'spec_current_changed', 'eval_report', 'status_changed'],
      (name, envelope) => {
        refresh();
        // N6: the saved proposal is read once and remembered as "none"; only a write to that file asks for it again.
        if (name === 'proposal' || (name === 'file_changed' && envelope?.data?.path === 'design/proposed-spec.json'))
          void cache.invalidateQueries({ queryKey: ['designer-proposal', revision, workspaceId] });
      });
    // Credentials and selected profiles keep their existing writers. Their UI
    // actions announce settlement only; the server read still decides every tile.
    window.addEventListener(blueprintRefreshEvent, refresh);
    return () => { close(); window.removeEventListener(blueprintRefreshEvent, refresh); };
  }, [cache, workspaceId, revision, refresh]);
  // The designer's turn settled (the first one names the agent from its purpose): read again. Not on mount, where the query reads.
  const settled = useRef(settlement);
  useEffect(() => { if (settled.current !== settlement) { settled.current = settlement; refresh(); } }, [settlement, refresh]);
  // the build is committed after the client's approval, while the designer's turn may still be running.
  useAfterBuildDecision(refresh);
  return query;
}

export function useBlueprintChanges(data: BlueprintRecord | undefined) {
  const previous = useRef<BlueprintRecord>();
  const [changes, setChanges] = useState<BlueprintTile['key'][]>([]);
  useEffect(() => {
    if (!data) return;
    const before = previous.current;
    previous.current = data;
    if (!before || before.fingerprint === data.fingerprint) return;
    if (data.build_identity !== before.build_identity && !data.changed_since_build) {
      setChanges([]); return;
    }
    const changed = data.tiles.filter(tile => {
      const old = before.tiles.find(item => item.key === tile.key);
      return !old || JSON.stringify(old) !== JSON.stringify(tile);
    }).map(tile => tile.key);
    if (changed.length) setChanges(changed);
  }, [data]);
  return changes;
}

/** A stage's name in the person's language; a stage this build does not know is shown as its key. */
function stageName(t: ReturnType<typeof useText>, key: string): string {
  const message = `blueprint.stage.${key}` as MessageKey;
  const text = t(message);
  return text === message ? key[0].toUpperCase() + key.slice(1) : text;
}
const symbols = { not_started: <Circle />, drafted: <CircleDashed />, verified: <CircleCheck />, needs_you: <CircleAlert /> };

/** 05.26: while the brain works on a tile, the tile shows a spinner and what it is doing. The label comes from the
 * tool.started frame's tool through one tool-to-verb map (plain words; the raw preview is for Advanced). It only
 * says what is being worked on. A state never changes from it, only from an engine record. Tools not listed show nothing. */
const composition = ['actions', 'guardrails', 'model'] as const;
const liveTools: Record<string, { tiles: readonly BlueprintTile['key'][]; label: MessageKey }> = {
  record_needs: { tiles: ['purpose'], label: 'blueprint.live.record_needs' },
  update_briefing: { tiles: ['purpose'], label: 'blueprint.live.update_briefing' },
  propose_pages: { tiles: ['knowledge'], label: 'blueprint.live.propose_pages' },
  ingest_pages: { tiles: ['knowledge'], label: 'blueprint.live.ingest_pages' },
  ingest_document: { tiles: ['knowledge'], label: 'blueprint.live.ingest_document' },
  web_extract: { tiles: ['knowledge'], label: 'blueprint.live.web_extract' },
  record_connection_need: { tiles: ['connections'], label: 'blueprint.live.record_connection_need' },
  test_connection: { tiles: ['connections'], label: 'blueprint.live.test_connection' },
  introspect_database: { tiles: ['connections'], label: 'blueprint.live.introspect_database' },
  design_decision: { tiles: composition, label: 'blueprint.live.design_decision' },
  write_adr: { tiles: composition, label: 'blueprint.live.write_adr' },
  check_spec: { tiles: composition, label: 'blueprint.live.check_spec' },
  propose_spec: { tiles: composition, label: 'blueprint.live.propose_spec' },
};

/** Reads the active brain turn's live tool frames from the designer turn's single stream (hooks/runTools; this opens
 * no connection) and reports the tiles being worked on. It renders nothing, and its cleanup clears every label. */
function LiveTiles({ runId, report }: {
  runId: string; report: (labels: Partial<Record<BlueprintTile['key'], MessageKey>>) => void;
}) {
  const tools = useRunTools(runId);
  useEffect(() => {
    const labels: Partial<Record<BlueprintTile['key'], MessageKey>> = {};
    for (const tool of tools) {
      const known = tool.state === 'running' ? liveTools[tool.tool] : undefined;
      if (known) for (const tile of known.tiles) labels[tile] = known.label;
    }
    report(labels);
  }, [tools, report]);
  useEffect(() => () => report({}), [report]);
  return null;
}

function openCredentialCard() {
  // An explicit click may move the person to the card (on a phone it lives in the Chat pane). Nothing else does.
  document.querySelector<HTMLButtonElement>('[role="tab"][aria-controls="designer-chat-pane"]')?.click();
  requestAnimationFrame(() => {
    const card = document.querySelector<HTMLElement>('[aria-label="Write-only credential card"]');
    card?.scrollIntoView({ block: 'nearest', behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
    card?.querySelector<HTMLElement>('input, button')?.focus({ preventScroll: true });
  });
}

/** 05.26: reaching Live completes the tracker and shows the one celebration. It plays only when this page SEES the step turn
 * (a reload of an agent that is already live just shows the line), and 05.23's reduced-motion rule turns the motion off. */
function useCelebration(live: string | undefined) {
  const before = useRef<string | undefined>();
  const [celebrate, setCelebrate] = useState(false);
  useEffect(() => {
    if (live === 'verified' && before.current !== undefined && before.current !== 'verified') setCelebrate(true);
    if (live !== 'verified') setCelebrate(false);
    before.current = live;
  }, [live]);
  return celebrate;
}

type BlueprintProps = { data?: BlueprintRecord; loading: boolean; error: boolean; refresh: () => void; working: boolean; workspaceId?: string };

/** The view (Simple or Advanced) decides whether a model is shown in words or as its id. A page without a query client (a card
 * fixture) has no view to ask: it is Simple. */
export function Blueprint(props: BlueprintProps) {
  return useContext(QueryClientContext) ? <BlueprintWithView {...props} /> : <BlueprintView {...props} advanced={false} />;
}
function BlueprintWithView(props: BlueprintProps) { return <BlueprintView {...props} advanced={useViewMode().advanced} />; }

function BlueprintView({ data, loading, error, refresh, working, workspaceId, advanced }: BlueprintProps & { advanced: boolean }) {
  const liveState = data?.steps.find(step => step.key === 'live')?.state;
  const celebrate = useCelebration(liveState);
  const [search] = useSearchParams();
  const runId = search.get('brain_run') || search.get('run') || '';
  const t = useText();
  const scope = useScopeAttributes();
  // M6: the host's fixed English sentences are shown in Persian when the language is Persian; any other text is shown as written.
  const host = useHostText();
  // D19, the Model tile names a model in words ("Claude Opus 5.5"), never as "provider:path/model-id".
  const words = (tile: BlueprintTile, text: string) => tile.key === 'model' ? friendlyModelsIn(text) : text;
  // U4: in Simple view the Guardrails summary names the profile and the budget in plain words (no request count, no six decimals).
  const said = (tile: BlueprintTile, text: string) => tile.key === 'guardrails' && !advanced ? host.simple(text) : host.phrase(text);
  const [live, setLive] = useState<Partial<Record<BlueprintTile['key'], MessageKey>>>({});
  const report = useCallback((labels: Partial<Record<BlueprintTile['key'], MessageKey>>) => setLive(old =>
    JSON.stringify(old) === JSON.stringify(labels) ? old : labels), []);
  if (error) return <div {...scope}><ErrorState title={t('blueprint.unavailable')} description={t('blueprint.unavailableText')}>
    <Button onClick={refresh}>{t('blueprint.retry')}</Button></ErrorState></div>;
  if (!data) return <Loader label={t('blueprint.loading')} />;
  return <section className="blueprint" aria-label={t('blueprint.region')} aria-busy={loading} {...scope}>
    <div className="blueprint-heading"><h2>{t('blueprint.title')}</h2><Button onClick={refresh} disabled={loading}>{t('blueprint.refresh')}</Button></div>
    {/* Design kit v2 pipeline: done steps mint; the first step not yet done is iris ("current") only while the brain works on the
        blueprint, and otherwise just "next" (neutral, no glow); the rest wait. */}
    <ol aria-label={t('blueprint.stages')} className="blueprint-stages">{data.steps.map(step => <li key={step.key} data-state={step.state}
      {...(step.key === data.steps.find(item => item.state !== 'verified')?.key ? (working ? { 'data-current': true } : { 'data-next': true }) : {})}>
      <span className="blueprint-stage-name">{stageName(t, step.key)}</span>
      <span dir="auto" className="bidi-auto">{host.phrase(step.summary)}</span></li>)}</ol>
    {liveState === 'verified' && <div role="status" className="blueprint-live" data-celebrate={celebrate ? 'true' : 'false'}>
      <strong>{t('blueprint.live')}</strong>
      {workspaceId && <Link className="blueprint-try" to={`/workspaces/${encodeURIComponent(workspaceId)}/agent/try`}>{t('blueprint.tryIt')}</Link>}</div>}
    {working && <p role="status" className="blueprint-working"><span aria-hidden="true" />{t('blueprint.working')}</p>}
    {working && runId && <LiveTiles key={runId} runId={runId} report={report} />}
    <p className="blueprint-readiness">{t('blueprint.ready', { ready: data.ready_count })}</p>
    {data.attention_count > 0 && <p>{t(data.attention_count === 1 ? 'blueprint.attention.one' : 'blueprint.attention', { count: data.attention_count })}</p>}
    <ul aria-label={t('blueprint.missing')} className="blueprint-missing">{data.missing.map(item => <li key={item}><span dir="auto" className="bidi-auto">{
      /^model:/i.test(item) ? friendlyModelsIn(host.missing(item)) : advanced || !/^guardrails:/i.test(item) ? host.missing(item)
        : host.missing(item.replace(/^([^:]+: )([\s\S]+)$/, (_all, head: string, rest: string) => head + host.simple(rest)))}</span></li>)}</ul>
    {data.changed_since_build && <p>{t('blueprint.changed')}</p>}
    <div className="blueprint-tiles">{data.tiles.map(tile => <Card key={tile.key}
      id={`blueprint-${tile.key}`} aria-label={t('blueprint.tile', { name: t(`blueprint.tile.${tile.key}`) })} data-state={tile.state} aria-busy={Boolean(live[tile.key])}
      className="blueprint-tile">
      <details><summary><span aria-hidden="true" className="blueprint-state">{symbols[tile.state]}</span>
        <span>{t(`blueprint.tile.${tile.key}`)}</span><span className="blueprint-state-name">{t(`blueprint.state.${tile.state}`)}</span></summary>
        {/* there is no purpose card; the purpose is confirmed once, on the build card. The host's older words for "not yet" say otherwise. */}
        <div className="blueprint-explanation"><p dir="auto" className="bidi-auto">{tile.key === 'purpose' && (tile.state === 'drafted' || tile.state === 'not_started')
          ? t('blueprint.purpose.pending') : words(tile, host.phrase(tile.explanation))}</p><p>{t('blueprint.origin')} <span dir="auto" className="bidi-auto">{host.phrase(tile.origin)}</span></p></div>
      </details><p dir="auto" className="bidi-auto">{words(tile, said(tile, tile.summary))}</p>
      {live[tile.key] && <p role="status" className="blueprint-working blueprint-tile-live"><span aria-hidden="true" />{t(live[tile.key]!)}</p>}
      {tile.action && <Button onClick={openCredentialCard}>{tile.action === 'add_key' ? t('blueprint.addKey') : t('blueprint.testConnection')}</Button>}
    </Card>)}</div>
  </section>;
}

/** Ported from hermes-agent@0a374d167 apps/desktop/src/components/assistant-ui/thread/changed-files-card.tsx:ChangedFilesCard, with changes.
 * One compact card and an explicit Review action; no automatic pane, focus or
 * scroll. Repository file/diff controls do not apply to the evidence read model.
 */
export function BlueprintChanges({ changes, review }: { changes: readonly string[]; review: () => void }) {
  const t = useText();
  const num = useNumber();
  if (!changes.length) return null;
  return <Card aria-label="Blueprint changes" className="blueprint-changes"><span>{t(changes.length === 1 ? 'agent.changes.one' : 'agent.changes.count', { count: num(changes.length) })}</span>
    <Button variant="quiet" onMouseDown={event => event.preventDefault()} onClick={review}>{t('agent.changes.review')}</Button></Card>;
}
