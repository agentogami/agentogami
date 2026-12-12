import { ApiFixError, requestJson, requestWithAuth } from './client';

// The Operator area's provider keys (hosts/admin_keys.py), hand-written like the other admin wires (plain JSON, no generated type).
// A key's value never comes back: a row carries the reference, where the key in use comes from and its last four characters.
export type KeySource = 'set_here' | 'server' | 'missing';
export type ProbeStep = { step: string; ok: boolean; outcome: string; status: number | null; first_word_ms?: number; total_ms?: number };
export type ProviderKeyRow = {
  ref: string; providers: string[];
  /** The roles that use it: `main`, `main.fallback.1`, `summarizer`, `embedding`, `judge`... */
  roles: string[];
  /** The roles whose own model (not a fallback) uses it. */
  first_for?: string[];
  /** The one address a key for it is sent to; null when its providers have different addresses (then it cannot be set here). */
  address: string | null; settable: boolean; source: KeySource;
  hint: string | null; set_at: string | null; set_by: string | null;
  previous: { hint: string; set_at: string } | null;
  last_used_day: string | null;
  /** Live agents read the server's key file, not this page; null when this server serves no live agents. */
  live_agents: { count: number; source: 'server_file' } | null;
};
export type KeyChange = { at: string; actor: string;
  action: 'key_set' | 'key_restored' | 'key_removed' | 'route_saved' | 'route_restored' | 'route_file' | 'key_refused' | 'key_tested';
  target: string; hint?: string;
  /** A model route's revision (saved, back to the server file) or the version used again (restored), and its note. */
  revision?: number; note?: string;
  /** A refused key change or a key check: `accepted`, `answered`, or the check's failure code (`key_refused`, `unreachable`...). */
  outcome?: string };
export type ProviderKeys = {
  store: 'on' | 'off'; store_setting: string; keys: ProviderKeyRow[];
  tenants_own_keys: { accounts: number; by_provider: Record<string, number> };
  first_run: boolean; changes: KeyChange[];
};
export type KeyCheck = { ok: boolean; steps: ProbeStep[] };

/** A refused key write: the host's sentence and code, plus the check's steps when the provider was asked. */
export class KeyWriteError extends ApiFixError {
  constructor(message: string, status: number, code: string | undefined, readonly steps: ProbeStep[]) {
    super(message, status, undefined, code);
  }
}

async function keyWrite<T>(path: string, init: RequestInit): Promise<T> {
  const response = await requestWithAuth(path, init);
  const body = await response.json().catch(() => undefined);
  if (response.ok) return body as T;
  throw new KeyWriteError((typeof body?.detail === 'string' && body.detail) || `HTTP ${response.status}`, response.status,
    typeof body?.code === 'string' ? body.code : undefined, Array.isArray(body?.steps) ? body.steps as ProbeStep[] : []);
}

// A reference may hold `/` (it is a path on the host); each part is encoded, the slashes are kept.
const keyPath = (ref: string) => `/api/admin/keys/${ref.split('/').map(encodeURIComponent).join('/')}`;

export const operatorKeysClient = {
  read: (signal?: AbortSignal) => requestJson<ProviderKeys>('/api/admin/keys', { signal }),
  replace: (ref: string, key: string, skipCheck = false) => keyWrite<ProviderKeyRow & { steps: ProbeStep[] }>(keyPath(ref),
    { method: 'PUT', body: JSON.stringify({ key, skip_check: skipCheck }) }),
  restore: (ref: string) => keyWrite<ProviderKeyRow>(`${keyPath(ref)}/restore`, { method: 'POST' }),
  remove: (ref: string) => keyWrite<ProviderKeyRow>(keyPath(ref), { method: 'DELETE' }),
  test: (ref: string, live = false) => keyWrite<KeyCheck>(`${keyPath(ref)}/test`, { method: 'POST', body: JSON.stringify({ live }) }),
};
