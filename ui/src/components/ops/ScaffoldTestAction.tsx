import { useEffect, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from '../../api/client';
import { useApiAuthRevision } from '../../hooks/useApiAuthRevision';
import { RUN_LABELS } from '../../runOutcome';
import { statusWords } from '../runWords';
import { useText } from '../../i18n';
import { NativeApprovals } from '../NativeApprovals';
import { Button, ErrorState, Loader } from '../ui/primitives';

type Props = { wsId: string; name: string; version: number; hash: string };

/** 05.20: a click requests a run. Only canonical GETs supply its approval IDs
 * and final state; a submit ACK cannot mark scaffold tests passed. */
export function ScaffoldTestAction(props: Props) {
  const revision = useApiAuthRevision();
  return <ScaffoldTestState key={`${revision}:${props.hash}`} {...props} revision={revision} />;
}

function ScaffoldTestState({ wsId, name, version, revision }: Props & { revision: number }) {
  const qc = useQueryClient();
  const t = useText();
  const [task, setTask] = useState('');
  const [runId, setRunId] = useState<string | null>(null);
  const key = useRef({ task: '', afterRun: null as string | null, value: crypto.randomUUID() });
  const tasks = useQuery({ queryKey: ['scaffold-tasks', revision, wsId], retry: false,
    queryFn: ({ signal }) => api.scaffoldTasks(wsId, signal) });
  const result = useQuery({ queryKey: ['scaffold-run', revision, runId], enabled: runId !== null, retry: false,
    queryFn: ({ signal }) => api.scaffoldResult(runId!, signal),
    refetchInterval: query => query.state.data && RUN_LABELS[query.state.data.status]?.terminal ? false : 1000 });
  const terminal = result.data !== undefined && RUN_LABELS[result.data.status]?.terminal === true;
  const start = useMutation({ mutationFn: async () => {
    if (key.current.task !== task || key.current.afterRun !== runId)
      key.current = { task, afterRun: runId, value: crypto.randomUUID() };
    return api.sandboxTest(wsId, name, { task, version, request_key: key.current.value });
  }, onSuccess: value => setRunId(value.run_id) });
  useEffect(() => {
    if (!terminal) return;
    void qc.invalidateQueries({ queryKey: ['tools', wsId] });
    void qc.invalidateQueries({ queryKey: ['ws-status', wsId] });
  }, [terminal, qc, wsId]);
  const error = tasks.error || start.error || result.error;
  return <div className="flex flex-col gap-2">
    {tasks.isLoading && <Loader label={t('tools.scaffold.loading')} />}
    {tasks.data?.tasks.length === 0 && <p>{t('tools.scaffold.noTask')}</p>}
    {tasks.data && tasks.data.tasks.length > 0 && <label>{t('tools.scaffold.taskLabel')}
      <select value={task} onChange={event => setTask(event.target.value)} disabled={runId !== null && !terminal}>
        <option value="">{t('tools.scaffold.choose')}</option>
        {tasks.data.tasks.map(item => <option key={item.task_id} value={item.task_id}>{item.objective}</option>)}
      </select>
    </label>}
    <Button onClick={() => start.mutate()} disabled={!task || start.isPending || runId !== null && !terminal}>
      {start.isPending ? t('tools.scaffold.requesting') : t('tools.scaffold.run')}
    </Button>
    {result.data && <p role="status">{RUN_LABELS[result.data.status]
      ? statusWords(t, result.data.status, null, RUN_LABELS[result.data.status].text) : t('tools.scaffold.statusUnavailable')}</p>}
    {runId && result.data && <NativeApprovals runId={runId} approvalIds={result.data.pending_approvals}
      onRefresh={async () => { await result.refetch(); }} />}
    {error && <ErrorState title={t('tools.scaffold.unavailable')} description={error instanceof Error ? error.message : String(error)} />}
  </div>;
}
