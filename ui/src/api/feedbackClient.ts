import { ApiFixError, requestJson } from './client';

// 05.55: the staff side of feedback. `/api/feedback/*` exists on every host (the Studio host has no `/v1`).
export type FlagResult = 'flagged' | 'already' | 'off' | 'not_staff';
export type FeedbackSwitch = { deployment: boolean; effective: boolean };

export const feedbackClient = {
  /** The client's own flag on one finished answer (the run's id is the message id). */
  async flag(runId: string, comment?: string): Promise<FlagResult> {
    try {
      await requestJson<unknown>('/api/feedback/flag', { method: 'POST',
        body: JSON.stringify(comment ? { message_id: runId, comment } : { message_id: runId }) });
      return 'flagged';
    } catch (reason) {
      if (reason instanceof ApiFixError) {
        if (reason.status === 409) return 'already';
        if (reason.status === 403) return /off/i.test(reason.message) ? 'off' : 'not_staff';
      }
      throw reason;
    }
  },
  settings: (workspaceId?: string, signal?: AbortSignal) => requestJson<FeedbackSwitch>(
    `/api/feedback/settings${workspaceId ? `?workspace_id=${encodeURIComponent(workspaceId)}` : ''}`, { signal }),
  setEnabled: (enabled: boolean, workspaceId?: string) => requestJson<{ scope: string; enabled: boolean; revision: number }>(
    '/api/feedback/settings', { method: 'PUT', body: JSON.stringify(workspaceId
      ? { scope: 'workspace', workspace_id: workspaceId, enabled } : { scope: 'deployment', enabled }) }),
};
