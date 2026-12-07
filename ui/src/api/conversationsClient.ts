/** 05.58 / the staff's conversation log. The host owns every row, count and state; this transport adds no display authority.
 * Nothing is copied into the browser beyond what a screen shows: a customer's comment arrives as `untrusted_comment` and is only
 * ever shown as quoted text. Same shape as qualityClient.ts (stale-read guard, shape check) and feedbackClient.ts (status to result). */
import { ApiFixError, getApiAuthRevision, requestJson, requestWithAuth } from './client';
import type { ConversationImportBody, ConversationImported, ConversationSourceState, RaisedFileImported, StudioCalls, StudioConversations, StudioDetail, StudioNumbers } from './generated';

export type ConversationSource = 'live' | 'test';
/** The query the tab sends. Every field is optional: a field that is not set is not sent (the host's defaults apply). */
export type ConversationQuery = {
  source?: 'live' | 'test'; feedback?: 'any' | 'up' | 'down' | 'flag'; from?: string; to?: string;
  language?: 'fa' | 'en' | 'other'; channel?: 'widget' | 'api' | 'schedule' | 'webhook' | 'test'; q?: string; run?: string;
  /** only conversations with an answer the agent itself marked low confidence or not resolved (its own estimate). */
  signal?: 'unsure';
  /** a visitor's conversation by its outcome, from what ran (the numbers page opens its lists with it). */
  outcome?: Outcome;
  /** a conversation with an answer the agent tagged with this id (from its client's closed list). */
  tag?: string;
};
export const outcomes = ['all', 'answered', 'resolved', 'said_no', 'unconfirmed', 'handed_off', 'not_picked_up', 'failed', 'unfinished',
  'solved', 'unhappy'] as const;   // the inbox's solved and unhappy lists
export type Outcome = typeof outcomes[number];
export type NumbersPeriod = StudioNumbers['period'];

/** the live agent's numbers for a period. Every count comes from the served agent's own SQL; null is "not measured". */
export async function readNumbers(workspaceId: string, period: NumbersPeriod, signal: AbortSignal): Promise<StudioNumbers> {
  const revision = getApiAuthRevision();
  const result = await requestJson<StudioNumbers>(`${base(workspaceId)}/numbers?period=${encodeURIComponent(period)}`, { signal, cache: 'no-store' });
  obsolete(signal, revision, 'numbers');
  if (!result || typeof result !== 'object' || !isState(result.live) || typeof result.first_day !== 'string') throw new Error('Numbers unavailable');
  return result;
}
export type ImportResult =
  | { kind: 'imported'; imported: ConversationImported }
  | { kind: 'already' }                                            // 409: that answer is already in the review set
  | { kind: 'unavailable'; state: ConversationSourceState };       // 503: the live source cannot be read

const base = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}/conversations`;
const one = (workspaceId: string, source: ConversationSource, sessionId: string) =>
  `${base(workspaceId)}/${source}/${encodeURIComponent(sessionId)}`;

const isState = (value: unknown): value is ConversationSourceState => {
  const state = value as ConversationSourceState | null;
  return !!state && typeof state === 'object' && (state.state === 'ok' || state.state === 'unavailable');
};

function obsolete(signal: AbortSignal, revision: number, what: string): void {
  if (signal.aborted || revision !== getApiAuthRevision()) throw new DOMException(`Obsolete ${what}`, 'AbortError');
}

export async function readConversations(workspaceId: string, query: ConversationQuery, cursor: string | undefined,
  signal: AbortSignal): Promise<StudioConversations> {
  const revision = getApiAuthRevision();
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) if (value) params.set(key, value);
  if (cursor) params.set('cursor', cursor);
  const text = params.toString();
  const result = await requestJson<StudioConversations>(text ? `${base(workspaceId)}?${text}` : base(workspaceId), { signal, cache: 'no-store' });
  obsolete(signal, revision, 'conversations');
  if (!result || typeof result !== 'object' || !Array.isArray(result.items) || !isState(result.live) || !isState(result.test))
    throw new Error('Conversations unavailable');
  return result;
}

export async function readConversation(workspaceId: string, source: ConversationSource, sessionId: string,
  signal: AbortSignal): Promise<StudioDetail> {
  const revision = getApiAuthRevision();
  const result = await requestJson<StudioDetail>(one(workspaceId, source, sessionId), { signal, cache: 'no-store' });
  obsolete(signal, revision, 'conversation');
  if (!result || typeof result !== 'object' || !isState(result.state)
    || (result.conversation != null && (typeof result.conversation !== 'object' || !Array.isArray(result.conversation.turns))))
    throw new Error('Conversation unavailable');
  return result;
}

/** what the agent did for one answer (its tool calls), read where the conversation is kept. Every text in it is data. */
export async function readTurnCalls(workspaceId: string, source: ConversationSource, sessionId: string, runId: string,
  signal: AbortSignal): Promise<StudioCalls> {
  const revision = getApiAuthRevision();
  const result = await requestJson<StudioCalls>(`${one(workspaceId, source, sessionId)}/turns/${encodeURIComponent(runId)}/calls`,
    { signal, cache: 'no-store' });
  obsolete(signal, revision, 'calls');
  if (!result || typeof result !== 'object' || !isState(result.state)
    || (result.calls != null && (typeof result.calls !== 'object' || !Array.isArray(result.calls.calls))))
    throw new Error('Calls unavailable');
  return result;
}

/** "Make this a test case": `{}` for the whole conversation (the host picks the answer), `{ run_id }` for one answer. It only
 * puts the item into the review set; nothing is sent to the designer from here. */
export async function importConversation(workspaceId: string, source: ConversationSource, sessionId: string,
  body: ConversationImportBody): Promise<ImportResult> {
  const response = await requestWithAuth(`${one(workspaceId, source, sessionId)}/import`, { method: 'POST', body: JSON.stringify(body) });
  const json: unknown = await response.json().catch(() => undefined);
  if (response.status === 201) return { kind: 'imported', imported: json as ConversationImported };
  if (response.status === 409) return { kind: 'already' };
  if (response.status === 503 && isState(json)) return { kind: 'unavailable', state: json };
  const detail = (json as { detail?: unknown; error?: unknown } | undefined);
  throw new ApiFixError(typeof detail?.error === 'string' && detail.error ? detail.error
    : typeof detail?.detail === 'string' && detail.detail ? detail.detail : `HTTP ${response.status}`, response.status);
}

/** the largest raised-answers file the host reads (`raised_file.MAX_FILE_BYTES`); a larger one is refused before it is sent. */
export const RAISED_FILE_BYTES = 1_000_000;
export type RaisedFileResult =
  | { kind: 'imported'; imported: RaisedFileImported }
  | { kind: 'refused'; reason: string; line: number };

/** the client uploads the raised-answers file their own container's console exported (or any file in its shape). Each line
 * becomes a review item of this agent; a line with a right answer is a raised answer, which the host turns into a test case. The
 * file goes in whole or not at all: a wrong line comes back with its number. Nothing is sent to the designer from here. */
export async function importRaisedFile(workspaceId: string, content: string): Promise<RaisedFileResult> {
  const response = await requestWithAuth(`${base(workspaceId)}/raised-file`, { method: 'POST', body: JSON.stringify({ content }) });
  const json: unknown = await response.json().catch(() => undefined);
  if (response.status === 201) return { kind: 'imported', imported: json as RaisedFileImported };
  const detail = json as { detail?: unknown; line?: unknown } | undefined;
  if (response.status === 422 && typeof detail?.detail === 'string' && typeof detail.line === 'number')
    return { kind: 'refused', reason: detail.detail, line: detail.line };
  throw new ApiFixError(typeof detail?.detail === 'string' && detail.detail ? detail.detail : `HTTP ${response.status}`, response.status);
}
