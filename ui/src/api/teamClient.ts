/** team invites (hosts/team_routes.py). The owner invites colleagues by email and removes them; an invited person joins with
 * a click (or by signing in, when they have no account yet); a member sees the team's live agents and leaves when they like. Every
 * route needs the person's Google sign-in; switched off on the host, each is a 404 and Studio shows nothing of it. */
import { ApiFixError, requestJson, requestWithAuth } from './client';

/** What an invited person may do: a builder works with the account's agents, a member talks to its team agents. */
export type InviteRole = 'builder' | 'member';
export type TeamPerson = {
  id: string; email: string; name: string | null; state: 'member' | 'pending';
  invited_at: string | null; accepted_at: string | null; expires_at: string | null;
  /** Absent from an older host: a member. */
  role?: InviteRole;
};
/** `roles`: what this account may invite (an account whose owner signs in as several people has no builders); absent from an
 * older host: members only. */
/** Why the owner may not invite: the host's team-join rule's own code and sentence (absent on an older host). */
export type InviteRefused = { code: string; message: string };
export type OwnerTeam = { role: 'owner'; can_invite: boolean; invite_refused?: InviteRefused | null; limits: { people: number; invites_per_day: number }; people: TeamPerson[];
  roles?: InviteRole[] };
export type MemberTeam = { role: 'member'; owner_email: string | null; you: TeamPerson | null };
/** A builder's view: the owner, themselves and a read-only list of the team. */
export type BuilderTeam = { role: 'builder'; owner_email: string | null; can_invite: false; you: TeamPerson | null; people: TeamPerson[] };
export type Invitation = { account_ref: string; owner_email: string | null; invited_at: string | null; expires_at: string | null;
  role?: InviteRole };
export type TeamAgent = { workspace_id: string; name: string };

/** One id per submit, reused on a retry of the same submit. */
export function newRequestId(): string {
  return `team-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

export const teamClient = {
  team: (signal?: AbortSignal) => requestJson<OwnerTeam | MemberTeam | BuilderTeam>('/api/account/team', { signal }),
  invite: (email: string, requestId: string, role: InviteRole = 'member') => requestJson<TeamPerson>('/api/account/team/invites',
    { method: 'POST', body: JSON.stringify({ email, request_id: requestId, role }) }),
  /** The owner changes a person's role. Builder to member ends that person's sessions at once. */
  setRole: (personId: string, role: InviteRole, requestId: string) => requestJson<TeamPerson>(
    `/api/account/team/${encodeURIComponent(personId)}`, { method: 'PATCH', body: JSON.stringify({ role, request_id: requestId }) }),
  remove: async (personId: string) => {
    const response = await requestWithAuth(`/api/account/team/${encodeURIComponent(personId)}`, { method: 'DELETE' });
    if (response.status !== 204) await settleRefusal(response);
  },
  leave: async () => {
    const response = await requestWithAuth('/api/account/team/leave', { method: 'POST', body: '{}' });
    if (response.status !== 204) await settleRefusal(response);
  },
  invitations: (signal?: AbortSignal) => requestJson<{ invitations: Invitation[] }>('/api/account/invitations', { signal }),
  join: (accountRef: string) => requestJson<{ role: InviteRole; team_owner_email: string | null }>(
    `/api/account/invitations/${encodeURIComponent(accountRef)}/join`, { method: 'POST', body: '{}' }),
  agents: (signal?: AbortSignal) => requestJson<{ agents: TeamAgent[] }>('/api/team/agents', { signal }),
};

/** A refusal of a route that answers 204 when it works: the host's plain sentence, as `requestJson` would raise it. */
async function settleRefusal(response: Response): Promise<never> {
  const body = await response.json().catch(() => undefined) as { detail?: unknown; code?: unknown } | undefined;
  throw new ApiFixError(typeof body?.detail === 'string' && body.detail ? body.detail : `HTTP ${response.status}`, response.status,
    undefined, typeof body?.code === 'string' ? body.code : undefined);
}
