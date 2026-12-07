/**  phase 1: the Connect panel's calls. Contract: docs/refactor/specs/developer-platform-mcp.md, "API contract between the
 * server and Studio builders". The page only shows what the host says. A key's secret is returned once by `createDeveloperKey` and
 * is never kept here (no cache, no storage): the caller holds it in component state until the person dismisses it. */
import { ApiFixError, requestWithAuth } from './client';

export type ConnectState = 'off' | 'not_live' | 'restart_needed' | 'internal_agent' | 'ready';
export type ConnectLimits = { runs_per_minute: number; requests_per_minute: number; concurrent_runs: number; max_keys: number };
export type ConnectView = {
  state: ConnectState;
  agent: { name: string; model: string; slug: string } | null;
  base_url: string | null;
  mcp_url: string | null;
  limits: ConnectLimits | null;
};
export type DeveloperKey = {
  id: string; name: string; hint: string; prefix: string; created_at: string; last_used_at: string | null;
  requests_total: number; requests_30d: number; rate_limited_30d: number; revoked_at: string | null;
};
export type CreatedKey = { key: DeveloperKey; secret: string };

const STATES: ReadonlyArray<ConnectState> = ['off', 'not_live', 'restart_needed', 'internal_agent', 'ready'];
const isObject = (value: unknown): value is Record<string, unknown> => value !== null && typeof value === 'object' && !Array.isArray(value);
const nullableText = (value: unknown) => value === null || value === undefined || typeof value === 'string';
const count = (value: unknown) => typeof value === 'number' && Number.isFinite(value) && value >= 0;

function readLimits(value: unknown): ConnectLimits | null {
  if (!isObject(value)) return null;
  const { runs_per_minute, requests_per_minute, concurrent_runs, max_keys } = value;
  return count(runs_per_minute) && count(requests_per_minute) && count(concurrent_runs) && count(max_keys)
    ? { runs_per_minute, requests_per_minute, concurrent_runs, max_keys } as ConnectLimits : null;
}

/** The host's answer, or null when it is not the contract's shape (an older host): the panel then says it is unavailable. */
export function readConnectView(value: unknown): ConnectView | null {
  if (!isObject(value) || !STATES.includes(value.state as ConnectState)) return null;
  const agent = value.agent;
  const named = isObject(agent) && typeof agent.name === 'string' && typeof agent.model === 'string' && typeof agent.slug === 'string'
    ? { name: agent.name, model: agent.model, slug: agent.slug } : null;
  if (!nullableText(value.base_url) || !nullableText(value.mcp_url)) return null;
  const view: ConnectView = { state: value.state as ConnectState, agent: named, base_url: (value.base_url as string | null | undefined) ?? null,
    mcp_url: (value.mcp_url as string | null | undefined) ?? null, limits: readLimits(value.limits) };
  // `ready` is only drawn with everything it shows; a ready answer without them is not trusted.
  return view.state === 'ready' && (!view.agent || !view.base_url || !view.limits) ? null : view;
}

function readKey(value: unknown): DeveloperKey | null {
  if (!isObject(value)) return null;
  const ok = typeof value.id === 'string' && typeof value.name === 'string' && typeof value.hint === 'string' && typeof value.created_at === 'string'
    && nullableText(value.last_used_at) && nullableText(value.revoked_at);
  if (!ok) return null;
  return { id: value.id as string, name: value.name as string, hint: value.hint as string,
    prefix: typeof value.prefix === 'string' ? value.prefix : 'alk_', created_at: value.created_at as string,
    last_used_at: (value.last_used_at as string | null | undefined) ?? null, requests_total: count(value.requests_total) ? value.requests_total as number : 0,
    requests_30d: count(value.requests_30d) ? value.requests_30d as number : 0, rate_limited_30d: count(value.rate_limited_30d) ? value.rate_limited_30d as number : 0,
    revoked_at: (value.revoked_at as string | null | undefined) ?? null };
}

/** The host's refusal: `status` and, for a 409, the contract's `detail.code` (`not_live`, `internal_agent`, `off`, `key_limit`). */
export class DeveloperKeysError extends ApiFixError {}

async function call(path: string, init?: RequestInit): Promise<{ status: number; body: unknown }> {
  const response = await requestWithAuth(path, { cache: 'no-store', ...init });
  const body: unknown = await response.json().catch(() => undefined);
  if (!response.ok) {
    const detail = isObject(body) ? body.detail : undefined;
    const code = isObject(detail) && typeof detail.code === 'string' ? detail.code : undefined;
    const message = isObject(detail) && typeof detail.message === 'string' ? detail.message : `HTTP ${response.status}`;
    throw new DeveloperKeysError(message, response.status, undefined, code);
  }
  return { status: response.status, body };
}

const root = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}`;

export async function readConnect(workspaceId: string, signal?: AbortSignal): Promise<ConnectView> {
  const { body } = await call(`${root(workspaceId)}/connect`, { signal });
  const view = readConnectView(body);
  if (!view) throw new DeveloperKeysError('Connect state unavailable', 502);
  return view;
}

export async function listDeveloperKeys(workspaceId: string, signal?: AbortSignal): Promise<DeveloperKey[]> {
  const { body } = await call(`${root(workspaceId)}/developer-keys`, { signal });
  const rows = isObject(body) && Array.isArray(body.keys) ? body.keys : null;
  if (!rows) throw new DeveloperKeysError('Keys unavailable', 502);
  return rows.map(readKey).filter((key): key is DeveloperKey => key !== null);
}

export async function createDeveloperKey(workspaceId: string, name: string): Promise<CreatedKey> {
  const { body } = await call(`${root(workspaceId)}/developer-keys`, { method: 'POST', body: JSON.stringify({ name }) });
  const key = isObject(body) ? readKey(body.key) : null;
  if (!key || !isObject(body) || typeof body.secret !== 'string' || body.secret === '') throw new DeveloperKeysError('Key not created', 502);
  return { key, secret: body.secret };
}

/** 204, and idempotent: a key that is already revoked is not an error. */
export async function revokeDeveloperKey(workspaceId: string, keyId: string): Promise<void> {
  await call(`${root(workspaceId)}/developer-keys/${encodeURIComponent(keyId)}`, { method: 'DELETE' });
}

export type ConnectionTest =
  | { kind: 'ok'; model: string | null }
  | { kind: 'wrong_key' }
  | { kind: 'forbidden' }
  | { kind: 'no_mcp' }
  | { kind: 'unavailable' }
  | { kind: 'limited' }
  | { kind: 'unreachable' };

/** "Test connection": `GET {base_url}/models` on THIS site (the path only, so a different host in the address can never receive the key
 * from this page, and no cross-origin rule gets in the way), with the key the person gave and nothing else: no Studio token, no cookie. */
export async function testConnection(baseUrl: string, key: string, signal?: AbortSignal): Promise<ConnectionTest> {
  let path: string;
  try { path = `${new URL(baseUrl, window.location.origin).pathname.replace(/\/+$/, '')}/models`; } catch { return { kind: 'unreachable' }; }
  let response: Response;
  try {
    response = await fetch(path, { method: 'GET', credentials: 'omit', cache: 'no-store', signal,
      headers: { Authorization: `Bearer ${key.trim()}`, Accept: 'application/json' } });
  } catch { return { kind: 'unreachable' }; }
  if (response.status === 401) return { kind: 'wrong_key' };
  if (response.status === 403) return { kind: 'forbidden' };
  if (response.status === 429) return { kind: 'limited' };
  if (!response.ok) return { kind: 'unavailable' };
  const body: unknown = await response.json().catch(() => undefined);
  const first = isObject(body) && Array.isArray(body.data) && isObject(body.data[0]) ? body.data[0].id : undefined;
  return { kind: 'ok', model: typeof first === 'string' ? first : null };
}

/** The `result.serverInfo.name` of an MCP `initialize` answer, which comes as one server-sent event (`data: {...}`) or, from a server that
 * prefers it, as plain JSON. Null when the text holds no such answer. */
export function readInitializeName(text: string): string | null {
  const candidates = text.trimStart().startsWith('{') ? [text]
    : text.split(/\r?\n/).filter(line => line.startsWith('data:')).map(line => line.slice(5).trim());
  for (const candidate of candidates) {
    let parsed: unknown;
    try { parsed = JSON.parse(candidate); } catch { continue; }
    const result = isObject(parsed) ? parsed.result : undefined;
    const info = isObject(result) ? result.serverInfo : undefined;
    if (isObject(info)) return typeof info.name === 'string' ? info.name : '';
  }
  return null;
}

/** "Test connection" for MCP ( phase 2, spec decision 7): the protocol's own `initialize` call, POSTed to the PATH of `mcp_url` on THIS
 * site, with the key the person gave and nothing else (`credentials: 'omit'`: no Studio token, no cookie). `ok.model` carries the server's name.
 * A 200 that holds no `result.serverInfo` is not an MCP server answering, so it is reported as unavailable. */
export async function testMcpConnection(mcpUrl: string, key: string, signal?: AbortSignal): Promise<ConnectionTest> {
  let path: string;
  try { path = new URL(mcpUrl, window.location.origin).pathname; } catch { return { kind: 'unreachable' }; }
  // The answer is one event and the stream ends; a server that held it open would otherwise hold the button, so reading stops after 20 s.
  const own = new AbortController();
  const stop = () => own.abort();
  signal?.addEventListener('abort', stop);
  const timer = window.setTimeout(stop, 20000);
  try {
    const response = await fetch(path, { method: 'POST', credentials: 'omit', cache: 'no-store', signal: own.signal,
      headers: { Authorization: `Bearer ${key.trim()}`, Accept: 'application/json, text/event-stream', 'Content-Type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize',
        params: { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'agentogami-studio-test', version: '1' } } }) });
    if (response.status === 401) return { kind: 'wrong_key' };
    if (response.status === 403) return { kind: 'forbidden' };
    if (response.status === 404) return { kind: 'no_mcp' };   // the served version does not answer MCP (an agent started before this release)
    if (response.status === 429) return { kind: 'limited' };
    if (!response.ok) return { kind: 'unavailable' };
    const name = readInitializeName(await response.text());
    return name === null ? { kind: 'unavailable' } : { kind: 'ok', model: name || null };
  } catch { return signal?.aborted ? { kind: 'unreachable' } : { kind: own.signal.aborted ? 'unavailable' : 'unreachable' }; }
  finally { window.clearTimeout(timer); signal?.removeEventListener('abort', stop); }
}
