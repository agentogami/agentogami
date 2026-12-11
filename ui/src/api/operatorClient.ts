import { useQuery } from '@tanstack/react-query';
import { ApiFixError, requestJson, requestWithAuth } from './client';
import type { AdminTenants } from './generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { authIdentity, useAuth } from '../hooks/useAuth';
import { viewStorageKey } from '../store/viewKey';

// M-low (e2e lane B): a person who is not an operator got a failed request on every page load, again every 15 seconds and
// on every focus, and a red 404 in the console each time. The host answers 403 or 404 to a non-operator; that answer is
// remembered for this browser tab and this sign-in, so the call is not made again until the token changes. A 401, a
// network failure or an operator are never remembered: those are rechecked as before.
// N6 (e2e lane A re-test): the answer was kept per tab only, so every new tab of the same sign-in asked once more and logged one more
// 404. It is now also kept for ten minutes for the whole browser (the host has no "who am I" read, so the first ask of a sign-in
// is the only way to learn the role; a permission change reaches a new tab after those minutes, and this tab on the next load).
const deniedKey = () => `agentogami:not-operator:${viewStorageKey(authIdentity())}`;
const REMEMBER_MS = 10 * 60_000;
function knownNotOperator(): boolean {
  try {
    if (sessionStorage.getItem(deniedKey()) === '1') return true;
    const at = Number(localStorage.getItem(deniedKey()));
    return Number.isFinite(at) && at > 0 && Date.now() - at >= 0 && Date.now() - at < REMEMBER_MS;
  } catch { return false; }
}
function rememberNotOperator(): void {
  try { sessionStorage.setItem(deniedKey(), '1'); } catch { /* it is then asked again next time */ }
  try { localStorage.setItem(deniedKey(), String(Date.now())); } catch { /* the other tabs ask for themselves */ }
}

/** The existing host grants these read projections with kernel.operator only.
 * A successful protected read is the permission check; tokens are opaque.
 * No browser setting or display control grants authority to the backend.
 */
export function useOperatorAccess() {
  const revision = useApiAuthRevision();
  // a denial is remembered per person; with a Google session the person is known once the host has answered who they are.
  // When Google auth is active and the visitor is signed out, skip the admin probe so first-time visitors get no 401 noise.
  const { loaded, google, signedIn, email, hasToken, operator, tokenChecked, tokenOperator } = useAuth();
  // A Google session the host says is not an operator's asks nothing (no 403/404 on every page). A stored token waits for the host's
  // session read about that token: one the host says is not an operator's asks nothing either; a host that does not say is asked
  // as before (the admin route still refuses a non-operator with its 404).
  const decided = hasToken ? tokenChecked && tokenOperator !== false : operator !== false;
  return useQuery({ queryKey: ['operator-access', revision, email], enabled: loaded && (!google || signedIn) && decided,
    queryFn: async ({ signal }) => {
      if (knownNotOperator()) throw new ApiFixError('Not an operator', 403);
      try { return await requestJson<AdminTenants>('/api/admin/tenants', { signal }); }
      catch (failure) {
        if (failure instanceof ApiFixError && (failure.status === 403 || failure.status === 404)) rememberNotOperator();
        throw failure;
      }
    },
    // NET-NEW: recheck permission every 15 seconds while open, plus on focus, for as long as the answer is yes (or not
    // yet known); this bounds stale navigation after a server-side permission change. A denial or 401 stops polling until auth changes.
    retry: false, refetchInterval: query => (query.state.error instanceof ApiFixError
      && (query.state.error.status === 401 || query.state.error.status === 403 || query.state.error.status === 404) ? false : 15000),
    refetchOnWindowFocus: query => !(query.state.error instanceof ApiFixError
      && (query.state.error.status === 401 || query.state.error.status === 403 || query.state.error.status === 404)) });
}

// the money caps an operator changes in the admin area. Amounts are whole micro-units of the currency (1 USD = 1,000,000);
// a cap that is null is not used in this deployment. The host's models live in Python, and this wire is hand-written until the
// next generated.ts run includes it.
// the brain's per-run limit (micro-units) and the background-task limit join them. Each is shown as the value in force, the
// file's value (the default) and whether it is saved; a save sends null for "use the file's value". `*_min` / `*_upper` are the
// bounds the host checks (the Home turn's own spend; the worker's claim limit minus one). A limit whose file value is null is not
// used in this deployment.
export type BudgetCaps = {
  currency: string;
  platform_day: number | null; trial_day: number | null; paid_day: number | null;
  paid_accounts: string[]; revision: number; source: 'files' | 'admin';
  updated_by: string | null; updated_at: string | null;
  today: { period: string; platform_spent: number; platform_held: number };
  per_run: number | null; per_run_file: number | null; per_run_saved: boolean; per_run_min: number | null;
  task_runs_max: number | null; task_runs_max_file: number | null; task_runs_max_saved: boolean; task_runs_max_upper: number | null;
};
export type BudgetCapsChange = Pick<BudgetCaps, 'platform_day' | 'trial_day' | 'paid_day' | 'paid_accounts' | 'revision'>
  & { per_run: number | null; task_runs_max: number | null };

export const budgetCapsClient = {
  read: (signal?: AbortSignal) => requestJson<BudgetCaps>('/api/admin/budget-caps', { signal }),
  save: (change: BudgetCapsChange) => requestJson<BudgetCaps>('/api/admin/budget-caps', { method: 'PUT', body: JSON.stringify(change) }),
};

// the admin panel's wire: people, models, system. These types match the hosts/admin routes; regenerate when generated
// (like BudgetCaps above, they are hand-written until the next generated.ts run includes them). An error body is
// {"detail": "<plain sentence>", "code": "<code>"}; ApiFixError.code carries the code.
export type PersonPlan = 'trial' | 'paid';
export type Person = {
  /** Opaque row id (the first 16 hex of the email's sha256): PATCH and DELETE address a person by it, never by the email. */
  id: string;
  email: string; name: string | null; account: string; plan: PersonPlan; admin: boolean;
  /** `deployment`: listed in the deploy file (read-only here, except the plan). `panel`: invited from this page. */
  source: 'deployment' | 'panel' | 'team';
  /** `member` for a person in another account's team (`team` is that account; `source` is `team` when they have no account of
   * their own); read-only here except Remove, which ends the membership. Absent from an older host: an owner. */
  role?: 'owner' | 'builder' | 'member'; team?: string | null;
  invited_by: string | null; invited_at: string | null;
  /** A panel invite that a deployment-file entry for the same email hides: shown as its own row; only Remove applies. */
  shadowed: boolean;
  /** US dollars (not micro-units); null when there is no budget row or no cap for the person. */
  today_spent_usd: number | null; day_cap_usd: number | null;
  //  (B7), hosts/admin_people.py: with billing on, the account's plan KEY from its subscription (`free`, `pro`, `max`, `ultra`) and
  // whether the operator marked the account paid by hand. Absent when billing is off: People then looks exactly as before. The column
  // appears when `billing_plan` is present; its name comes from the public catalog.
  billing_plan?: string | null; billing_comped?: boolean;
};
export type People = { invites_enabled: boolean; people: Person[] };
export type PersonInvite = { email: string; plan: PersonPlan; admin: boolean };
export type PersonChange = { plan?: PersonPlan; admin?: boolean };
export type AdminModelRow = {
  role: string; provider: string; model: string;
  /** 0: the role's own model; n: the n-th model of its fallback chain, tried in that order when the role's model fails. */
  fallback?: number;
  input_usd_per_mtok: number | null; output_usd_per_mtok: number | null;
  cache_read_usd_per_mtok: number | null; cache_write_usd_per_mtok: number | null;
  window: number | null; max_output: number | null;
};
export type AdminModels = { source: string; models: AdminModelRow[] };
export type AdminSystem = {
  version: string; contracts_version: string; healthy: boolean;
  google_signin: boolean; web_search: boolean; knowledge_embeddings: boolean;
  /** SK-A3: this host has the Brain skills page (the brain host only). */
  brain_skills?: boolean;
};

const personPath = (id: string) => `/api/admin/people/${encodeURIComponent(id)}`;
export const peopleClient = {
  read: (signal?: AbortSignal) => requestJson<People>('/api/admin/people', { signal }),
  invite: (invite: PersonInvite) => requestJson<Person>('/api/admin/people', { method: 'POST', body: JSON.stringify(invite) }),
  change: (id: string, change: PersonChange) => requestJson<Person>(personPath(id), { method: 'PATCH', body: JSON.stringify(change) }),
  remove: async (id: string): Promise<void> => {
    const response = await requestWithAuth(personPath(id), { method: 'DELETE' });
    if (response.ok) return;   // 204: nothing to read
    const body = await response.json().catch(() => undefined);
    throw new ApiFixError((typeof body?.detail === 'string' && body.detail) || `HTTP ${response.status}`, response.status,
      undefined, typeof body?.code === 'string' ? body.code : undefined);
  },
};
export const adminModelsClient = {
  read: (signal?: AbortSignal) => requestJson<AdminModels>('/api/admin/models', { signal }),
};
export const adminSystemClient = {
  read: (signal?: AbortSignal) => requestJson<AdminSystem>('/api/admin/system', { signal }),
};

// SK-A3: the admin panel's Brain skills wire (hosts/admin_brain_skills.py), hand-written like the types above. Only the brain host has
// these routes (any other host answers 404, which hides the section). A saved set takes effect when the brain next starts.
export type SkillFinding = { path: string; line: number; rule: string; message: string };
export type SkillVersion = {
  pin: string; name: string; description: string; files: string[]; cautions: { path: string; line: number; what: string }[];
  created_by: string; created_at: string | null;
  /** In the set this server started with. */
  live: boolean;
  /** In the saved set (live after the next start). */
  on: boolean;
};
export type SkillSetSummary = { pins: string[]; disabled: string[]; revision: number; updated_by: string | null; updated_at: string | null };
export type SkillPreview = { lines: string[]; chars: number; budget: number; count: number; max: number };
export type BrainSkills = {
  takes_effect: 'next_start';
  live: { revision: number; pins: string[]; disabled: string[]; skipped: { name: string; reason: string }[] };
  saved: SkillSetSummary;
  /** The saved set differs from the one this server started with. */
  waiting: boolean;
  history: SkillSetSummary[];
  built_ins: { name: string; description: string; pin: string; on: boolean; live: boolean }[];
  skills: { name: string; versions: SkillVersion[] }[];
  preview: SkillPreview;
};
export type SkillDraft = { skill_md: string; files?: Record<string, string> };
export type SkillCheck = {
  ok: boolean; name: string; description: string; pin: string | null; body_words: number;
  findings: SkillFinding[]; cautions: { path: string; line: number; what: string }[]; preview: SkillPreview;
};
export type SkillSetChange = { pins: string[]; disabled: string[]; revision: number };
/** A refused save or switch: the host's sentence and code, plus each finding (file, line, fixed message) when the checks refused. */
export class SkillWriteError extends ApiFixError {
  constructor(message: string, status: number, code: string | undefined, readonly findings: SkillFinding[]) {
    super(message, status, undefined, code);
  }
}
async function skillWrite<T>(path: string, init: RequestInit): Promise<T> {
  const response = await requestWithAuth(path, init);
  const body = await response.json().catch(() => undefined);
  if (response.ok) return body as T;
  throw new SkillWriteError((typeof body?.detail === 'string' && body.detail) || `HTTP ${response.status}`, response.status,
    typeof body?.code === 'string' ? body.code : undefined, Array.isArray(body?.findings) ? body.findings as SkillFinding[] : []);
}
export const brainSkillsClient = {
  read: (signal?: AbortSignal) => requestJson<BrainSkills>('/api/admin/brain-skills', { signal }),
  validate: (draft: SkillDraft) => requestJson<SkillCheck>('/api/admin/brain-skills/validate', { method: 'POST', body: JSON.stringify(draft) }),
  save: (draft: SkillDraft) => skillWrite<SkillVersion>('/api/admin/brain-skills', { method: 'POST', body: JSON.stringify(draft) }),
  version: (pin: string) => requestJson<{ pin: string; name: string; description: string; files: Record<string, string> }>(
    `/api/admin/brain-skills/versions/${encodeURIComponent(pin)}`),
  switch: (change: SkillSetChange) => skillWrite<SkillSetSummary & { takes_effect: 'next_start'; waiting: boolean }>(
    '/api/admin/brain-skills/set', { method: 'PUT', body: JSON.stringify(change) }),
};
