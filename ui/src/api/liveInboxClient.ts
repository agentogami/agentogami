/** RF-53: the live agents' cards in the Inbox. The host reads each live agent's staff desk through the Go live deployer and
 * decides a card only for the signed-in staff member's own click; the browser sends the card's revision and the digest of the
 * action it showed, never the arguments. */
import { ApiFixError, requestJson, requestWithAuth } from './client';
import type {
  ConversationSourceState, DeskApproval, DeskRule, DeskRuleChange, DeskUnknown, LiveDecision, LiveDecisionBody, LiveInbox, LiveResolutionBody, LiveRuleBody, LiveRuleOutcome,
  LiveRules,
} from './generated';

export type LiveDecisionResult =
  | { kind: 'decided'; status: string | null }
  | { kind: 'conflict' }                                  // 409: decided already, changed, or expired: read the Inbox again
  | { kind: 'gone' }                                      // 404: the agent no longer holds this card
  | { kind: 'unavailable'; state: ConversationSourceState };   // 503: the live agent cannot be reached now

async function settle(response: Response): Promise<LiveDecisionResult> {
  const json = await response.json().catch(() => undefined) as LiveDecision | undefined;
  if (response.status === 200 && json?.outcome === 'decided') return { kind: 'decided', status: json.status ?? null };
  if (response.status === 409) return { kind: 'conflict' };
  if (response.status === 404 && json?.outcome === 'gone') return { kind: 'gone' };
  if (response.status === 503 && json?.state) return { kind: 'unavailable', state: json.state };
  const detail = json as { detail?: unknown } | undefined;
  throw new ApiFixError(typeof detail?.detail === 'string' && detail.detail ? detail.detail : `HTTP ${response.status}`, response.status);
}

/** what setting or changing an approval rule came to. `refused` carries the served agent's reason code. */
export type LiveRuleResult =
  | { kind: 'set'; rule: DeskRule | null }
  | { kind: 'changed' }
  | { kind: 'refused'; code: string | null }
  | { kind: 'conflict' }
  | { kind: 'gone' }
  | { kind: 'unavailable'; state: ConversationSourceState };

async function settleRule(response: Response): Promise<LiveRuleResult> {
  const json = await response.json().catch(() => undefined) as LiveRuleOutcome | undefined;
  if (response.status === 200 && json?.outcome === 'set') return { kind: 'set', rule: json.rule ?? null };
  if (response.status === 200 && json?.outcome === 'changed') return { kind: 'changed' };
  if (response.status === 422 && json?.outcome === 'refused') return { kind: 'refused', code: json.code ?? null };
  if (response.status === 409) return { kind: 'conflict' };
  if (response.status === 404 && json?.outcome === 'gone') return { kind: 'gone' };
  if (response.status === 503 && json?.state) return { kind: 'unavailable', state: json.state };
  const detail = json as { detail?: unknown } | undefined;
  throw new ApiFixError(typeof detail?.detail === 'string' && detail.detail ? detail.detail : `HTTP ${response.status}`, response.status);
}

const rulesPath = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}/approval-rules`;

export const liveInboxClient = {
  read: (signal?: AbortSignal) => requestJson<LiveInbox>('/api/live-inbox', { signal, cache: 'no-store' }),
  decideApproval: async (workspaceId: string, approval: Pick<DeskApproval, 'approval_id' | 'revision' | 'digest'>,
    decision: LiveDecisionBody['decision']): Promise<LiveDecisionResult> => {
    const body: LiveDecisionBody = { decision, revision: approval.revision, digest: approval.digest };
    return settle(await requestWithAuth(
      `/api/workspaces/${encodeURIComponent(workspaceId)}/live-approvals/${encodeURIComponent(approval.approval_id)}`,
      { method: 'POST', body: JSON.stringify(body) }));
  },
  /** What became of a write nobody could confirm: the person's own answer, with the digest of the write they were shown. */
  resolveUnknown: async (workspaceId: string, item: Pick<DeskUnknown, 'op_id' | 'digest'>,
    resolution: LiveResolutionBody['resolution']): Promise<LiveDecisionResult> => {
    const body: LiveResolutionBody = { resolution, digest: item.digest };
    return settle(await requestWithAuth(`/api/workspaces/${encodeURIComponent(workspaceId)}/live-unknown/${encodeURIComponent(item.op_id)}`,
      { method: 'POST', body: JSON.stringify(body) }));
  },
  /** a live agent's approval rules; a 503 answer still carries the reason the agent could not be read. */
  readRules: async (workspaceId: string, signal?: AbortSignal): Promise<LiveRules> => {
    const response = await requestWithAuth(rulesPath(workspaceId), { signal, cache: 'no-store' });
    const json = await response.json().catch(() => undefined) as LiveRules | undefined;
    if ((response.status === 200 || response.status === 503) && json) return json;
    throw new ApiFixError(`HTTP ${response.status}`, response.status);
  },
  addRule: async (workspaceId: string, body: LiveRuleBody): Promise<LiveRuleResult> =>
    settleRule(await requestWithAuth(rulesPath(workspaceId), { method: 'POST', body: JSON.stringify(body) })),
  changeRule: async (workspaceId: string, rule: Pick<DeskRule, 'rule_id' | 'revision'>, state: DeskRuleChange['state']): Promise<LiveRuleResult> => {
    const body: DeskRuleChange = { state, revision: rule.revision };
    return settleRule(await requestWithAuth(`${rulesPath(workspaceId)}/${encodeURIComponent(rule.rule_id)}`,
      { method: 'POST', body: JSON.stringify(body) }));
  },
};
