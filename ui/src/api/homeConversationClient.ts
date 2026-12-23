import { requestJson } from './client';
import { projectHistory, type DesignerHistory } from './designerClient';
import type { HomeConversation, HomeNewBody, HomeStartBody, HomeTranscript, WorkspaceRunResult } from './generated';

// BF.6 (brain-first-studio §3.1, §4 BF.6): the person's Home conversation with the brain. The host derives the session from the
// signed-in person, so no id is ever named here; a Home message never creates a workspace. Display projections only: neither
// the transcript nor a run id gives admission authority.
export const homeConversationClient = {
  /** The person's CURRENT saved Home conversation, in the same part projection as the design transcript: its newest 20 turns, or (with
   * `before`, the `earlier` cursor of a page) the 20 before that run. */
  async transcript(signal?: AbortSignal, before?: string): Promise<DesignerHistory> {
    const query = before ? `?before=${encodeURIComponent(before)}` : '';
    return projectHistory(await requestJson<HomeTranscript>(`/api/home/transcript${query}`, { signal }), 'home');
  },
  /** The person's own Home turn whose "Start building" card made this agent, from any of their Home conversations; no messages when none did. */
  async briefOrigin(workspaceId: string, signal?: AbortSignal): Promise<DesignerHistory> {
    return projectHistory(await requestJson<HomeTranscript>(`/api/home/transcript?brief_of=${encodeURIComponent(workspaceId)}`, { signal }), 'home');
  },
  /** leave the Home conversation `sessionId` (as the transcript showed it) for a fresh one. 200 `{session_id}`: the host's current
   * session, which is the new one, or the one already current when this page was stale. 409 while a run of the conversation is not finished. */
  newConversation: (sessionId: string) => requestJson<HomeConversation>('/api/home/conversations', {
    method: 'POST', body: JSON.stringify({ session_id: sessionId } satisfies HomeNewBody) }),
  /** 202 `{run_id}`; the same run for the same `request_key`. A busy conversation answers 409 (`SessionBusyError`); 403 is a refusal. */
  start: (body: HomeStartBody) => requestJson<{ run_id: string }>('/api/home/runs', { method: 'POST', body: JSON.stringify(body) }),
  /** A run's saved state, by the generic run route (the Home run has no workspace). */
  result: (_workspaceId: string, runId: string, signal?: AbortSignal) => requestJson<WorkspaceRunResult>(
    `/api/runs/${encodeURIComponent(runId)}`, { signal }),
};
