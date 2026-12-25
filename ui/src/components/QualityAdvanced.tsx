import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { readCases } from '../api/advancedClient';
import type { CaseRow } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { Badge, Button, Card, EmptyState, ErrorState, Loader } from './ui/primitives';
import { CopyId } from './ui/CopyId';
import { plainReason } from './QualityTab';
import { qualityRunReason } from './runWords';
import { caseLineWords } from './testWords';
import { translate } from '../i18n';
import { expectedLead, resultNames, sourceNames, tileLabel } from './qualityNames';
import './AdvancedViews.css';

// Advanced stays English (i18n/index.tsx): a run-failure line is said in English words, never as the host's class name.
const english = (key: Parameters<typeof translate>[1], vars?: Record<string, string | number>) => translate('en', key, vars);

/** 05.54 Advanced half (05.27): every test question with its source and evidence, and editing.
 *
 * An edit never writes here. "Prepare the change" drafts a brain request that carries the exact next set, the same
 * way Improve and Add my questions do: the person reads it and presses Send, the brain stages that draft
 * (`stage_quality_set`), and the client approves `approve_quality_set`, which is QualityService.publish and makes a NEW
 * immutable set version (04.95, T05.54b). The old version, its cases and its reports stay as they were. */
const MAX_REQUEST = 60_000;
const filters = { all: 'All questions', notpassed: 'Did not pass', passed: 'Passed', untested: 'Not tested yet' } as const;
type Filter = keyof typeof filters;

const keep = (row: CaseRow, filter: Filter) => filter === 'all' || (filter === 'untested' ? row.result === null
  : filter === 'passed' ? row.result === 'passed' : row.result !== null && row.result !== 'passed');

/** The edited case: only the question and what is expected change; kind, source, provenance and privacy stay. */
export function editedCase(row: CaseRow, input: string, expected: string): Record<string, unknown> | null {
  if (!row.case || !input.trim()) return null;
  const next = JSON.parse(JSON.stringify(row.case)) as Record<string, unknown>;
  next.input = input.trim();
  const body = { ...(next.expected as Record<string, unknown>) };
  if (row.expected_kind === 'answer') { if (!expected.trim()) return null; body.answer = expected.trim(); }
  else if (row.expected_kind === 'criteria') {
    const lines = expected.split('\n').map(line => line.trim()).filter(Boolean);
    if (lines.length === 0) return null;
    body.criteria = lines;
  }
  next.expected = body;
  return next;
}

/** The request that asks the brain to stage the next set: every approved question, this one changed. The edited question's
 * old version is named in `removes`, so the new set replaces it instead of keeping both (a change keeps every case it does
 * not name), and the client's card shows the replacement before anything is published. */
export function setRequest(row: CaseRow, changed: Record<string, unknown>, all: readonly CaseRow[], settings: unknown): string {
  const cases = all.filter(item => item.case).map(item => item.id === row.id ? changed : item.case);
  return `Make a new version of my test set with one change: the question "${row.name}" is now "${String(changed.input)}" with the expected result as shown below.\n`
    + 'Stage exactly this set under a new draft name with stage_quality_set (its removes names the old version of this question), '
    + 'then publish it with publish_quality_change so I can approve it on my card. Change nothing else.\n\n'
    + JSON.stringify({ cases, settings: settings ?? {}, removes: [row.id] });
}

export function QualityAdvanced({ workspaceId, onAsk }: { workspaceId: string; onAsk: (request: string) => void }) {
  const revision = useApiAuthRevision();
  const cases = useQuery({ queryKey: ['quality-cases', revision, workspaceId], retry: false,
    queryFn: ({ signal }) => readCases(workspaceId, signal) });
  const [filter, setFilter] = useState<Filter>('all');
  const [editing, setEditing] = useState<{ id: string; input: string; expected: string } | null>(null);
  const [problem, setProblem] = useState('');
  if (cases.isError) return <ErrorState title="Test questions unavailable" description="The full list of test questions could not be read.">
    <Button onClick={() => void cases.refetch()}>Retry</Button></ErrorState>;
  if (!cases.data) return <Loader label="Getting the test questions" />;
  const data = cases.data;
  const shown = data.cases.filter(row => keep(row, filter));

  function prepare(row: CaseRow) {
    if (!editing) return;
    const changed = editedCase(row, editing.input, editing.expected);
    if (!changed) { setProblem('Write the question and what is expected before preparing the change.'); return; }
    const request = setRequest(row, changed, data.cases, data.settings);
    if (request.length > MAX_REQUEST) { setProblem('This set is too large to send in one message. Ask the Brain to make the change instead.'); return; }
    setProblem(''); setEditing(null); onAsk(request);
  }

  return <section className="adv-cases" aria-label="All test questions">
    <div className="adv-case-head"><h3>All test questions</h3>
      {data.set_version && <CopyId value={data.set_version} what="the tested set" />}
      {data.evaluation_id && <CopyId value={data.evaluation_id} what="the latest report" />}</div>
    <Card aria-label="Where the questions came from" className="adv-card"><h3>Where the questions came from</h3>
      {Object.keys(data.by_source).length === 0 ? <p>There are no test questions yet.</p>
        : <ul>{Object.entries(data.by_source).map(([key, count]) => <li key={key}>{sourceNames[key] ?? key}: {count}</li>)}</ul>}
      <p className="adv-muted">A change to a question makes a new version of the set after you approve it. Earlier versions and their reports are kept. The safety checks are part of every set and cannot be edited.</p>
    </Card>
    {data.cases.length === 0 ? <EmptyState title="No test questions yet" description="Use Add my questions, or ask the Brain to draft some from your knowledge." /> : <>
      <label className="ui-field">Show<select aria-label="Show questions" value={filter} onChange={event => setFilter(event.target.value as Filter)}>
        {(Object.keys(filters) as Filter[]).map(key => <option key={key} value={key}>{filters[key]}</option>)}</select></label>
      <p>{shown.length} of {data.cases.length} shown</p>
      {data.cases_hidden > 0 && <p className="adv-muted">{data.cases_hidden} more questions are not shown here.</p>}
      <ol aria-label="Test questions">{shown.map(row => <li key={row.id} className="adv-case" aria-label={`Question: ${row.name}`}>
        <div className="adv-case-head"><h4 dir="auto" className="bidi-auto">{row.name}</h4>
          {row.result === null ? <Badge tone="neutral">Not tested yet</Badge>
            : row.result === 'passed' ? <Badge mark tone="success">Passed</Badge> : <Badge mark tone="danger">{resultNames[row.result]}</Badge>}
          <Badge tone="neutral">{sourceNames[row.source] ?? row.source}</Badge><Badge tone="neutral">{tileLabel(row.tile)}</Badge>
          <Badge tone="neutral">{row.difficulty.replace('_', ' ')}</Badge>
          {row.privacy === 'sensitive' && <Badge>Sensitive</Badge>}
          <CopyId value={row.id} what={`the question ${row.name}`} /></div>
        <p className="adv-muted">Source: {row.provenance}</p>
        {row.expected.length > 0 && <div><strong>{expectedLead[row.expected_kind]}:</strong>
          <ul>{row.expected.map(line => <li key={line}>{line}</li>)}</ul></div>}
        {row.why.length > 0 && <div><strong>Evidence from the last test:</strong><ul>{row.why.map(line => { const own = caseLineWords(line); return <li key={line}>{own ? english(own.key as Parameters<typeof translate>[1], own.vars) : qualityRunReason(english, line) ?? plainReason(line)}</li>; })}</ul></div>}
        {row.editable && editing?.id !== row.id && <div><Button onClick={() => { setProblem(''); setEditing({ id: row.id, input: row.name,
          expected: row.expected_kind === 'criteria' ? row.expected.join('\n') : row.expected_kind === 'answer' ? row.expected[0] ?? '' : '' }); }}>Edit</Button></div>}
        {editing?.id === row.id && <form aria-label={`Edit ${row.name}`} onSubmit={event => { event.preventDefault(); prepare(row); }}>
          <label className="ui-field">Question<textarea aria-label="Question text" value={editing.input} onChange={event => setEditing({ ...editing, input: event.target.value })} /></label>
          {(row.expected_kind === 'answer' || row.expected_kind === 'criteria') && <label className="ui-field">
            {row.expected_kind === 'answer' ? 'Expected answer' : 'The answer should (one point per line)'}
            <textarea aria-label="Expected result" value={editing.expected} onChange={event => setEditing({ ...editing, expected: event.target.value })} /></label>}
          {row.expected_kind === 'behavior' && <p className="adv-muted">The expected behavior of this question cannot be edited here.</p>}
          {problem && <p role="alert">{problem}</p>}
          <div className="ui-actions"><Button onClick={() => { setEditing(null); setProblem(''); }}>Cancel</Button>
            <Button type="submit" variant="primary">Prepare the change</Button></div>
          <p className="adv-muted">This drafts a request to the Brain. Nothing changes until you send it and approve the new version.</p>
        </form>}
      </li>)}</ol></>}
  </section>;
}
