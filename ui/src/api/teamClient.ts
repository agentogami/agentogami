/** team invites (hosts/team_routes.py). The owner invites colleagues by email and removes them; an invited person joins with
 * a click (or by signing in, when they have no account yet); a member sees the team's live agents and leaves when they like. Every
 * route needs the person's Google sign-in; switched off on the host, each is a 404 and Studio shows nothing of it. */
import { ApiFixError, requestJson, requestWithAuth } from './client';

export type TeamPerson = {
  id: string; email: string; name: string | null; state: 'member' | 'pending';
  invited_at: string | null; accepted_at: string | null; expires_at: string | null;
};
export type OwnerTeam = { role: 'owner'; can_invite: boolean; limits: { people: number; invites_per_day: number }; people: TeamPerson[] };
export type MemberTeam = { role: 'member'; owner_email: string | null; you: TeamPerson | null };
export type Invitation = { account_ref: string; owner_email: string | null; invited_at: string | null; expires_at: string | null };
export type TeamAgent = { workspace_id: string; name: string };

/** One id per submit, reused on a retry of the same submit. */
export function newRequestId(): string {
  return `team-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

export const teamClient = {
  team: (signal?: AbortSignal) => requestJson<OwnerTeam | MemberTeam>('/api/account/team', { signal }),
  invite: (email: string, requestId: string) => requestJson<TeamPerson>('/api/account/team/invites',
    { method: 'POST', body: JSON.stringify({ email, request_id: requestId }) }),
  remove: async (personId: string) => {
    const response = await requestWithAuth(`/api/account/team/${encodeURIComponent(personId)}`, { method: 'DELETE' });
    if (response.status !== 204) await settleRefusal(response);
  },
  leave: async () => {
    const response = await requestWithAuth('/api/account/team/leave', { method: 'POST', body: '{}' });
    if (response.status !== 204) await settleRefusal(response);
  },
  invitations: (signal?: AbortSignal) => requestJson<{ invitations: Invitation[] }>('/api/account/invitations', { signal }),
  join: (accountRef: string) => requestJson<{ role: 'member'; team_owner_email: string | null }>(
    `/api/account/invitations/${encodeURIComponent(accountRef)}/join`, { method: 'POST', body: '{}' }),
  agents: (signal?: AbortSignal) => requestJson<{ agents: TeamAgent[] }>('/api/team/agents', { signal }),
};

/** A refusal of a route that answers 204 when it works: the host's plain sentence, as `requestJson` would raise it. */
async function settleRefusal(response: Response): Promise<never> {
  const body = await response.json().catch(() => undefined) as { detail?: unknown; code?: unknown } | undefined;
  throw new ApiFixError(typeof body?.detail === 'string' && body.detail ? body.detail : `HTTP ${response.status}`, response.status,
    undefined, typeof body?.code === 'string' ? body.code : undefined);
}
