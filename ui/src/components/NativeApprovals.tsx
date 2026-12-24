import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { listPendingApprovals } from '../api/approvalClient';
import type { PendingApprovalView } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { DecisionLine, KernelApprovalCard, type ApprovalDecisionCommitted } from './KernelApprovalCard';
import { Button, ErrorState, Loader } from './ui/primitives';

export type NativeApprovalsProps = {
  runId: string; approvalIds: ReadonlyArray<string>; onRefresh: () => void | Promise<void>;
  onRequestChanges?: () => void;
  /** Each acknowledged decision, once (Studio uses it so a build card's history record does not repeat the line). */
  onCommitted?: (event: ApprovalDecisionCommitted) => void;
  /** What the conversation above already shows as the person's messages of this run: a decision's note among them is not said twice. */
  saidTexts?: ReadonlyArray<string>;
  /** Send the person's message again, for a card the platform's update ended. */
  onAskAgain?: () => void;
};

/** 05.13 mounts 05.14's one native decision surface. The canonical run read
 * supplies eligible IDs; neither model text nor a stream payload supplies them. */
export function NativeApprovals(props: NativeApprovalsProps) {
  const authRevision = useApiAuthRevision();
  return <RunApprovals key={`${authRevision}:${props.runId}`} {...props} authRevision={authRevision} />;
}

function RunApprovals({ runId, approvalIds, onRefresh, onRequestChanges, onCommitted, saidTexts, onAskAgain, authRevision }:
  NativeApprovalsProps & { authRevision: number }) {
  const ids = [...new Set(approvalIds)].sort();
  const [committed, setCommitted] = useState<ApprovalDecisionCommitted[]>([]);
  const [deciding, setDeciding] = useState<PendingApprovalView[]>([]);
  const pending = useQuery({ queryKey: ['native-run-approvals', authRevision, runId, ids],
    enabled: ids.length > 0, retry: false,
    queryFn: ({ signal }) => listPendingApprovals({ runId, approvalIds: ids, signal }) });
  async function refresh() { await onRefresh(); if (ids.length) await pending.refetch(); }
  const rows = new Map(pending.data?.filter(approval => approval.run_id === runId && ids.includes(approval.approval_id))
    .map(approval => [approval.approval_id, approval]));
  // The decision event/result GET can remove a pending ID before its POST ACK.
  // Keep only in-flight owners, in this keyed auth/run scope, until they settle.
  // Their original revision/key remains mounted, with all stale controls hidden.
  for (const approval of deciding) rows.set(approval.approval_id, approval);
  return <>
    {committed.map(event => <DecisionLine key={`${event.approvalId}:${event.revision}`} message={event.message}
      note={event.note !== undefined && saidTexts?.includes(event.note) ? undefined : event.note} />)}
    {pending.isLoading && <Loader label="Getting requested approvals" />}
    {pending.isError && <ErrorState title="Approvals unavailable" description="The requested actions could not be loaded.">
      <Button onClick={() => void refresh()}>Retry approvals</Button></ErrorState>}
    {[...rows.values()].filter(approval => !committed.some(event => event.approvalId === approval.approval_id)).map(approval => <KernelApprovalCard
      key={`${approval.approval_id}:${approval.revision}`} approval={approval} onRefresh={refresh} onAskAgain={onAskAgain}
      active={ids.includes(approval.approval_id)} onPendingChange={busy => setDeciding(old => busy
        ? [...old.filter(item => item.approval_id !== approval.approval_id), approval]
        : old.filter(item => item.approval_id !== approval.approval_id || item.revision !== approval.revision))}
      onRequestChanges={onRequestChanges} onCommitted={event => {
        setCommitted(old => old.some(item => item.approvalId === event.approvalId && item.revision === event.revision) ? old : [...old, event]);
        onCommitted?.(event);
      }} />)}
  </>;
}
