import { useQuery } from '@tanstack/react-query';
import { api, retryTransportOnce } from '../api/client';
import { readBlueprint } from '../api/blueprintClient';
import { readGates } from '../api/advancedClient';
import { readQuality } from '../api/qualityClient';
import { CompositionReport } from './CompositionReport';
import { friendlyModelsIn } from './modelName';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText, type MessageKey } from '../i18n';
import { ungradedOf, ungradedWords } from './testWords';
import type { QualityTotals } from '../api/generated';
import { gradedCounts } from './gradedCounts';
import { isRawHash, shortHash, useCurrentBuild, type CurrentBuild } from './versionName';
import { Badge, Card, EmptyState, ErrorState, Loader } from './ui/primitives';
import { useAgentNext } from './StatusStrip';
import './AdvancedViews.css';

/** 05.27 Checks tab (Advanced): each readiness check with the record it rests on. It only reads what the
 * engine already stores: the gate ladder (status.json gates, set by verified events only), the blueprint's tiles
 * (each with the origin of its state), the saved design's validation report, the persisted sandbox test output of
 * each custom tool, and the latest stored test result. Nothing here sets, clears or approves a check. */
const gateOrder: readonly (readonly [string, string])[] = [
  ['needs_confirmed', 'You confirmed what the agent is for'], ['urls_approved', 'You approved the list of pages'],
  ['ingest_verified', 'Your pages were read and stored'], ['business_confirmed', 'You confirmed the summary of your business'],
  ['connection_tested', 'A connection test passed'], ['scopes_approved', 'You approved what the agent may reach'],
  ['spec_valid', 'The design passed its checks'], ['spec_confirmed', 'You confirmed the design'],
  ['tools_tested', 'Custom tools passed their tests'], ['tool_registered', 'You approved a custom tool'],
  ['first_run_ok', 'A first test run finished'], ['eval_accepted', 'You accepted the test results'],
  ['shipped', 'The agent is live'],
];
const tileNames = { purpose: 'Purpose', knowledge: 'Knowledge', connections: 'Connections', actions: 'Actions', guardrails: 'Guardrails', model: 'Model' } as const;
const tileStates = { not_started: 'Not started', drafted: 'Drafted', verified: 'Verified', needs_you: 'Needs you' } as const;

export function ChecksTab({ workspaceId }: { workspaceId: string }) {
  const revision = useApiAuthRevision();
  const gates = useQuery({ queryKey: ['gates', revision, workspaceId], retry: false,
    // A failed gate sends no event: the page reads the record again.
    refetchInterval: 10_000, queryFn: ({ signal }) => readGates(workspaceId, signal) });
  const blueprint = useQuery({ queryKey: ['blueprint', revision, workspaceId], retry: retryTransportOnce,
    queryFn: ({ signal }) => readBlueprint(workspaceId, signal) });
  const composition = useQuery({ queryKey: ['composition', revision, workspaceId], retry: false,
    queryFn: () => api.workspaceComposition(workspaceId) });
  const tools = useQuery({ queryKey: ['tools-checks', revision, workspaceId], retry: false,
    queryFn: () => api.tools(workspaceId) });
  const quality = useQuery({ queryKey: ['quality', revision, workspaceId], retry: false,
    queryFn: ({ signal }) => readQuality(workspaceId, signal) });
  const findings = composition.data ? [...composition.data.report.refusals, ...(composition.data.report.validation?.refusals ?? [])] : [];
  const tested = (tools.data?.tools ?? []).filter(tool => tool.sandbox_report);
  const report = quality.data?.report ?? null;
  const build = useCurrentBuild(workspaceId);
  // Two lines whose ledger events nothing in this engine records any more (`ingest_completed`, `deploy_completed`): they read the
  // records the header reads (the agent's one read, `GET …/next`: the stored sources and the live view), so a live agent with stored
  // pages never reads "Not yet" here. Only a "passed" is taken from that read; nothing here sets a gate.
  const next = useAgentNext(workspaceId).data;
  const recorded: Record<string, boolean> = { ingest_verified: (next?.read ?? 0) > 0,
    shipped: next?.live?.status === 'live' || next?.live?.still_serving != null };
  return <div className="adv-checks">
    <Card aria-label="Readiness checks" className="adv-card"><h3>Readiness checks</h3>
      {gates.isError ? <ErrorState title="Checks unavailable" description="The readiness checks could not be read." />
        : !gates.data ? <Loader label="Getting the readiness checks" />
        : <ol className="adv-ladder">{gateOrder.map(([key, label]) => {
          const stored = gates.data.gates[key]?.state;
          const state = stored !== 'passed' && stored !== 'failed' && recorded[key] ? 'passed' : stored;
          return <li key={key} data-gate={key} data-state={state ?? 'waiting'}><span>{label}</span>
            <Badge mark tone={state === 'passed' ? 'success' : state === 'failed' ? 'danger' : 'neutral'}>
              {state === 'passed' ? 'Passed' : state === 'failed' ? 'Failed' : 'Not yet'}</Badge></li>;
        })}</ol>}
      {gates.data && Object.entries(gates.data.dirty).some(([, changed]) => changed)
        && <p>Changed since the last build: {Object.entries(gates.data.dirty).filter(([, changed]) => changed).map(([name]) => name).join(', ')}.</p>}
    </Card>
    <Card aria-label="What each part rests on" className="adv-card"><h3>What each part of the blueprint rests on</h3>
      {blueprint.isError ? <ErrorState title="Blueprint unavailable" description="The records behind the blueprint could not be read." />
        : !blueprint.data ? <Loader label="Getting the records" />
        : <ul className="adv-records">{blueprint.data.tiles.map(tile => <li key={tile.key} data-tile={tile.key} data-state={tile.state}>
          <strong>{tileNames[tile.key]}</strong> <Badge mark tone={tile.state === 'verified' ? 'success' : tile.state === 'needs_you' ? 'warning' : 'neutral'}>{tileStates[tile.state]}</Badge>
          <p dir="auto" className="bidi-auto">{tile.key === 'model' ? friendlyModelsIn(tile.summary) : tile.summary}</p><p>Origin: <span dir="auto" className="bidi-auto">{tile.origin}</span></p></li>)}</ul>}
    </Card>
    <Card aria-label="Design validation" className="adv-card"><h3>Design validation</h3>
      {composition.isError ? <p>No saved design has been checked yet.</p>
        : !composition.data ? <Loader label="Getting the validation report" />
        : <><Badge mark tone={composition.data.report.ok ? 'success' : 'warning'}>{composition.data.report.ok ? 'The saved design passes' : 'Changes needed before building'}</Badge>
          {findings.length > 0 && <ul aria-label="Validation findings">{findings.map((finding, index) =>
            <li key={`${finding.rule}:${finding.where}:${index}`}>{finding.message}{finding.hint && ` ${finding.hint}`}</li>)}</ul>}</>}
    </Card>
    {/* the Composition step is no longer in the flow; operators still see what the saved design declares (read only). */}
    <CompositionReport workspaceId={workspaceId} readOnly className="adv-card" />
    <Card aria-label="Test output" className="adv-card"><h3>Test output</h3>
      {tools.isError ? <p>The tool test output could not be read.</p> : !tools.data ? <Loader label="Getting the test output" />
        : tested.length === 0 ? <EmptyState title="No tool tests yet" description="A custom tool's test output appears here after it has been tested." />
        : tested.map(tool => <details key={tool.name} className="adv-test"><summary>{tool.name.replace(/[_.]/g, ' ')} · {tool.sandbox_report!.ok ? 'passed' : 'failed'}</summary>
          <pre aria-label={`Test output of ${tool.name.replace(/[_.]/g, ' ')}`}>{(tool.sandbox_report!.stdout ?? '') + (tool.sandbox_report!.stderr ? `\n${tool.sandbox_report!.stderr}` : '')}</pre></details>)}
    </Card>
    <Card aria-label="Latest test result" className="adv-card"><h3>Latest test result</h3>
      {quality.isError ? <p>The latest test result could not be read.</p> : !quality.data ? <Loader label="Getting the latest result" />
        : report === null ? <p>Your agent has not been tested on your questions yet.</p>
        : <TestResultLine totals={report.totals} untested={report.untested?.length ?? 0} version={report.current.version} build={build} />}
    </Card>
  </div>;
}

/** The latest test result, counted as every other place counts it (`gradedCounts`): a case with no verdict is not graded and never
 * an answer to improve; the version is its number when it is the current build's, otherwise a short hash. */
function TestResultLine({ totals, untested, version, build }: { totals: QualityTotals; untested: number; version: string; build: CurrentBuild }) {
  const t = useText();
  const counts = gradedCounts(totals.passed, totals.of, totals.failed);
  const nothing = ungradedOf({ passed: totals.passed, of: totals.of, failed: totals.failed, untested, stopped: totals.incomplete });
  const fact = nothing ? (words => t(words.key as MessageKey, words.vars))(ungradedWords(nothing, totals.of, 'fact'))
    : counts.notGraded > 0 ? t('strip.fact.testsGraded', { passed: counts.passed, graded: counts.graded, n: counts.notGraded })
    : t('strip.fact.tests', { passed: totals.passed, of: totals.of });
  const named = build.hash !== null && build.hash === version && build.number !== null ? t('version.number', { n: build.number })
    : `version ${isRawHash(version) ? shortHash(version) : version}`;
  const verdict = counts.failed > 0 ? ' Some things to improve.' : counts.notGraded === 0 && totals.passed === totals.of ? ' Everything passed.' : '';
  return <p>{fact} · <bdi>{named}</bdi>.{verdict}</p>;
}
