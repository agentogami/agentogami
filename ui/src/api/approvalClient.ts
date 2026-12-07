/** 05.14 uses only the existing authenticated native approval route/body. */
import { requestJson } from './client';
import type { Approval, DecisionBody, PendingApprovalView } from './generated';

export type PendingApprovalQuery = { runId?: string; approvalIds?: ReadonlyArray<string>; signal?: AbortSignal };
// Existing server constant: kernel/policy/decisions.py:MAX_APPROVAL_PAGE = 100.
const APPROVAL_PAGE_LIMIT = 100;

export async function listPendingApprovals({ runId, approvalIds, signal }: PendingApprovalQuery = {}): Promise<PendingApprovalView[]> {
  if (approvalIds?.length === 0) return [];
  const ids = approvalIds === undefined ? undefined : new Set(approvalIds);
  const matched = new Map<string, PendingApprovalView>();
  for (let offset = 0; ; offset += APPROVAL_PAGE_LIMIT) {
    const rows = await requestJson<PendingApprovalView[]>(
      `/api/approvals?status=pending&limit=${APPROVAL_PAGE_LIMIT}&offset=${offset}`, { signal });
    for (const row of rows) {
      if ((runId === undefined || row.run_id === runId) && (ids === undefined || ids.has(row.approval_id))) {
        matched.set(row.approval_id, row);
      }
    }
    // The existing JSON array contract has a bounded limit; a short page ends
    // it. Stop earlier when all canonical pending IDs for this run were found.
    if (rows.length < APPROVAL_PAGE_LIMIT || (ids !== undefined && matched.size === ids.size)) return [...matched.values()];
  }
}

export function decideApproval(approval: Pick<PendingApprovalView, 'approval_id' | 'revision'>,
  decision: DecisionBody['decision'], note?: string): Promise<Approval> {
  const body: DecisionBody = { decision, revision: approval.revision, ...(note === undefined ? {} : { note }) };
  return requestJson<Approval>(`/api/approvals/${encodeURIComponent(approval.approval_id)}`, {
    method: 'POST', body: JSON.stringify(body),
  });
}
