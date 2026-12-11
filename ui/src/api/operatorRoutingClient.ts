import { ApiFixError, requestJson, requestWithAuth } from './client';

// The Operator area's model routing (hosts/admin_routing.py), hand-written like the other admin wires (plain JSON, no generated type).
export type RouteLink = {
  model: string; provider: string; name: string; window: number | null; max_output: number | null;
  input_usd_per_mtok: number | null; output_usd_per_mtok: number | null; key_ref: string | null; key_ok: boolean | null;
};
export type RouteRole = {
  role: string; label: string; editable: boolean;
  /** `operator`: saved on this page; `file`: the server file's chain. Read-only rows carry `reason` instead. */
  source?: 'operator' | 'file'; reason?: 'pinned_per_test_set' | 'pinned_per_index';
  chain: RouteLink[]; file_chain: string[];
};
export type RouteChoice = { model: string; provider: string; name: string; window: number; max_output: number;
  input_usd_per_mtok: number | null; output_usd_per_mtok: number | null; key_ok: boolean };
export type RouteChain = { model: string; fallback: string[] };
export type RouteVersion = { revision: number; roles: Record<string, RouteChain>; note: string | null; updated_by: string | null;
  updated_at: string | null };
/** A save's warnings: a fallback with a smaller window, or a first model whose provider has no key (`runs_on`: the model the role
 * answers on until a key is set). Neither stops the save. */
export type RouteWarning = { where: string; code: 'smaller_window'; model: string; window: number; primary_window: number }
  | { where: string; code: 'no_key'; model: string; runs_on: string };
export type Routing = {
  revision: number; source: 'operator' | 'file'; note: string | null; updated_by: string | null; updated_at: string | null;
  roles: RouteRole[]; choices: RouteChoice[]; max_fallbacks: number; accounts_own_brain_model: number; history: RouteVersion[];
  warnings?: RouteWarning[];
};
export type RouteRefusal = { where: string; message: string };
export type LinkTest = { model: string; ok: boolean; outcome: string; status: number | null; first_word_ms?: number | null;
  total_ms?: number | null };
export type ChainTest = { role: string; ok: boolean; links: LinkTest[] };

/** A refused routing write: the host's sentence and code, plus one line per refusal of a save. */
export class RouteWriteError extends ApiFixError {
  constructor(message: string, status: number, code: string | undefined, readonly refusals: RouteRefusal[]) {
    super(message, status, undefined, code);
  }
}

async function routeWrite<T>(path: string, init: RequestInit): Promise<T> {
  const response = await requestWithAuth(path, init);
  const body = await response.json().catch(() => undefined);
  if (response.ok) return body as T;
  throw new RouteWriteError((typeof body?.detail === 'string' && body.detail) || `HTTP ${response.status}`, response.status,
    typeof body?.code === 'string' ? body.code : undefined, Array.isArray(body?.refusals) ? body.refusals as RouteRefusal[] : []);
}

export const operatorRoutingClient = {
  read: (signal?: AbortSignal) => requestJson<Routing>('/api/admin/routing', { signal }),
  save: (revision: number, roles: Record<string, RouteChain>, note?: string) => routeWrite<Routing>('/api/admin/routing',
    { method: 'PUT', body: JSON.stringify({ revision, roles, ...(note ? { note } : {}) }) }),
  restore: (revision: number, current: number) => routeWrite<Routing>('/api/admin/routing/restore',
    { method: 'POST', body: JSON.stringify({ revision, current }) }),
  test: (role: string) => routeWrite<ChainTest>('/api/admin/routing/test', { method: 'POST', body: JSON.stringify({ role }) }),
};
