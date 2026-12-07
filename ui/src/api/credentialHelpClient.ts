/** 05.56: the guided steps of a credential card and the "send to my developer" link, through the ONE auth seam.
 * Every answer is checked strictly; a reply that is not the expected shape is "unavailable", never partly shown. */
import { requestJson, requestWithAuth } from './client';
import { databaseOf, type ConnectionNeed } from './credentialClient';

export type GuideStep = { text: string; statement?: string };
export type Guide = { guide: string; title: string; steps: GuideStep[]; egress_ip: string | null };
export type InviteState = 'live' | 'used' | 'expired' | 'revoked';
export type Invite = { invite_id: string; label: string | null; language: 'en' | 'fa'; state: InviteState;
  created_at: string; expires_at: string; used_at: string | null };
export type MadeInvite = { invite_id: string; path: string; expires_at: string };

const object = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const states: readonly string[] = ['live', 'used', 'expired', 'revoked'];
const refPattern = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

function ref(value: string): string {
  if (!refPattern.test(value)) throw new Error('Invalid credential ref');
  return encodeURIComponent(value);
}

export async function loadGuide(need: ConnectionNeed, signal: AbortSignal): Promise<Guide> {
  const query = new URLSearchParams({ kind: need.kind, service: need.service });
  const database = databaseOf(need);
  if (database) {
    query.set('database', database.database); query.set('schema', database.schema);
    query.set('port', String(database.port));
  }
  const result = await requestJson<unknown>(`/api/credential-steps?${query}`, { signal, cache: 'no-store' });
  if (!object(result) || typeof result.guide !== 'string' || typeof result.title !== 'string' || !Array.isArray(result.steps) ||
      !(result.egress_ip === null || typeof result.egress_ip === 'string') ||
      result.steps.some(step => !object(step) || typeof step.text !== 'string' ||
        !(step.statement === undefined || typeof step.statement === 'string'))) throw new Error('Invalid steps');
  return result as Guide;
}

export async function makeInvite(need: ConnectionNeed, label: string, language: 'en' | 'fa', signal: AbortSignal): Promise<MadeInvite> {
  const body = { kind: need.kind, service: need.service, language, ...(label.trim() ? { label: label.trim() } : {}),
    ...(databaseOf(need) ? { destination: databaseOf(need) } : {}) };
  const result = await requestJson<unknown>(`/api/credentials/${ref(need.ref)}/invite`, { method: 'POST', signal, cache: 'no-store', body: JSON.stringify(body) });
  if (!object(result) || typeof result.invite_id !== 'string' || typeof result.expires_at !== 'string' ||
      typeof result.path !== 'string' || !/^\/c\/cit1\.[A-Za-z0-9_.-]+$/.test(result.path)) throw new Error('Invalid link');
  return result as MadeInvite;
}

export async function listInvites(credentialRef: string, signal: AbortSignal): Promise<Invite[]> {
  const result = await requestJson<unknown>(`/api/credentials/${ref(credentialRef)}/invites`, { signal, cache: 'no-store' });
  if (!object(result) || !Array.isArray(result.invites) || result.invites.some(row => !object(row) ||
      typeof row.invite_id !== 'string' || typeof row.state !== 'string' || !states.includes(row.state) ||
      typeof row.expires_at !== 'string' || !(row.label === null || typeof row.label === 'string'))) throw new Error('Invalid links');
  return result.invites as Invite[];
}

export async function withdrawInvite(inviteId: string, signal: AbortSignal): Promise<void> {
  if (!/^[0-9a-f]{32}$/.test(inviteId)) throw new Error('Invalid link id');
  const response = await requestWithAuth(`/api/credentials/invites/${inviteId}`, { method: 'DELETE', signal, cache: 'no-store' });
  if (response.status !== 204) throw new Error('Link was not withdrawn');
}
