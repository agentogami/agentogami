import { useEffect, useRef } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useSearchParams } from 'react-router-dom';
import { readActivity } from '../api/advancedClient';
import type { ActivityStep } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useRunTools } from '../hooks/runTools';
import type { LiveTool } from '../hooks/useKernelRun';
import { elapsed, toolLabel } from './RunActivity';
import { Badge, Button, EmptyState, ErrorState, Loader } from './ui/primitives';
import { CopyId } from './ui/CopyId';
import { Fold } from './Fold';
import './AdvancedViews.css';

/** 05.27 Activity tab (Advanced): each brain step with its tool, input and result previews and duration.
 * During a run it shows 02.24's live frames (published by the designer turn; this opens no connection). After a reload
 * it rebuilds the steps from the durable message history through the host's redacting read. Both halves are
 * redacted by the host before they get here; this tab only displays them and has no authority over a run.
 * Grouping of the summary line follows Hermes apps/desktop/.../tool/run-summary.ts:summarizeToolRun (L192). */
type Row = { key: string; tool: string; state: 'running' | 'done' | 'failed' | 'closed' | 'pending' | 'refused'; duration: number | null; callId: string;
  input: string | null; result: string | null; note?: string };

const stateText: Record<Row['state'], string> = { running: 'In progress', done: 'Done', failed: 'Failed', closed: 'Ended early', pending: 'No result kept', refused: 'Did not run' };
// A step that never ran reads in the present tense ("Updating a file"), never "Updated a file".
const label = (tool: string, state: Row['state']) => toolLabel({ tool, state: state === 'running' ? 'running' : 'done' } as LiveTool, state === 'running' || state === 'refused');

function liveRow(tool: LiveTool): Row {
  return { key: `live:${tool.tool_call_id}`, tool: tool.tool, callId: tool.tool_call_id, duration: tool.duration ?? null,
    state: tool.state, input: null, result: null, note: tool.reason || tool.preview || tool.note };
}
function savedRow(step: ActivityStep): Row {
  return { key: `saved:${step.run_id}:${step.tool_call_id}`, tool: step.tool, callId: step.tool_call_id, duration: step.duration,
    state: step.state === 'completed' ? 'done' : step.state === 'error' ? 'failed' : 'pending', input: step.input, result: step.result };
}

// NET-NEW (presentation only): the box of a text shows about ten rows of 80 characters before it scrolls (`.adv-steps pre`). A text that fits is
// shown whole; of a longer one the first half of the box stays, and a fold opens the rest.
const ROW_CHARS = 80, FIRST_ROWS = 5;

/** The first rows of a long text and the rest of it, cut after a line or, in a very long line, after a word: put together they are the text. */
function firstRows(text: string): [string, string] {
  const lines = text.match(/[^\n]*\n|[^\n]+$/g) ?? [];
  const rows = (line: string) => Math.max(1, Math.ceil(line.length / ROW_CHARS));
  if (lines.reduce((sum, line) => sum + rows(line), 0) <= 2 * FIRST_ROWS) return [text, ''];
  let at = 0, left = FIRST_ROWS;
  for (const line of lines) {
    if (rows(line) > left) {
      if (at === 0) at = line.lastIndexOf(' ', FIRST_ROWS * ROW_CHARS - 1) + 1 || Array.from(line.slice(0, FIRST_ROWS * ROW_CHARS)).slice(0, -1).join('').length;
      break;
    }
    at += line.length; left -= rows(line);
  }
  return [text.slice(0, at), text.slice(at)];
}

/** One text a step was given or gave back. Its two parts run in one direction, the one of its first letter (as `dir="auto"` finds it). */
function StepText({ name, label, text }: { name: string; label: string; text: string }) {
  const [first, rest] = firstRows(text);
  const dir = /^\P{L}*[\p{Script=Arabic}\p{Script=Hebrew}]/u.test(text) ? 'rtl' : 'ltr';
  return <><span className="adv-muted">{name}</span><pre dir={dir} aria-label={label}>{first || '(none)'}</pre>
    {rest && <Fold summary="Show the rest"><pre dir={dir} aria-label={`${name}, the rest`}>{rest}</pre></Fold>}</>;
}

export function ActivityTab({ workspaceId }: { workspaceId: string }) {
  const revision = useApiAuthRevision();
  const [search] = useSearchParams();
  const runId = search.get('brain_run') || search.get('run') || '';
  const live = useRunTools(runId);
  const running = live.some(tool => tool.state === 'running');
  const saved = useQuery({ queryKey: ['brain-activity', revision, workspaceId], retry: false,
    refetchInterval: running ? 3000 : false, queryFn: ({ signal }) => readActivity(workspaceId, signal) });
  // The turn just ended: read the saved record once so the live rows are replaced by the durable ones.
  const was = useRef(false);
  useEffect(() => {
    if (was.current && !running) void saved.refetch();
    was.current = running;
  }, [running]); // eslint-disable-line react-hooks/exhaustive-deps
  const liveRows = live.map(liveRow);
  // A run shown live is not repeated from the saved record.
  const savedRows = (saved.data?.steps ?? []).filter(step => !(liveRows.length > 0 && step.run_id === runId)).map(savedRow);
  const rows = [...savedRows, ...liveRows];
  const groups = new Map<string, number>();
  for (const row of rows) if (row.state !== 'refused') { const text = label(row.tool, row.state === 'running' ? 'done' : row.state); groups.set(text, (groups.get(text) ?? 0) + 1); }
  const summary = [...groups].map(([text, count]) => count > 1 ? `${text} (${count} times)` : text).join(' · ') || (rows.length > 0 ? stateText.refused : '');
  if (saved.isError && rows.length === 0) return <ErrorState title="Activity unavailable" description="The steps of your design conversation could not be read.">
    <Button onClick={() => void saved.refetch()}>Retry</Button></ErrorState>;
  if (!saved.data && rows.length === 0) return <Loader label="Getting the steps" />;
  return <section className="adv-activity" aria-label="Activity" aria-busy={saved.isFetching}>
    <div className="adv-step-head"><h3>What the Brain did</h3>{runId && <CopyId value={runId} what="this run" />}
      <Button variant="quiet" disabled={saved.isFetching} onClick={() => void saved.refetch()}>Refresh</Button></div>
    {rows.length === 0 ? <EmptyState title="No steps yet" description="Each tool the Brain uses while it designs your agent is listed here." />
      : <><p aria-label="Summary of steps">{summary}</p>
        {(saved.data?.steps_hidden ?? 0) > 0 && <p className="adv-muted">{saved.data!.steps_hidden} earlier steps are not shown.</p>}
        <ol className="adv-steps" aria-label="Steps">{rows.map(row => <li key={row.key} data-state={row.state}>
          <div className="adv-step-head"><strong>{label(row.tool, row.state)}</strong><code>{row.tool}</code>
            <Badge mark tone={row.state === 'failed' ? 'danger' : row.state === 'done' ? 'success' : 'neutral'}>{stateText[row.state]}</Badge>
            {row.duration !== null && <span>{elapsed(row.duration)}</span>}
            <CopyId value={row.callId} what={`the step ${label(row.tool, row.state)}`} /></div>
          {row.input !== null && <StepText name="Input" label="Input preview" text={row.input} />}
          {row.result !== null && <StepText name="Result" label="Result preview" text={row.result} />}
          {row.note && <StepText name="Latest preview" label="Live preview" text={row.note} />}
        </li>)}</ol></>}
  </section>;
}
