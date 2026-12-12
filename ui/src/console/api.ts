// Docker feature step 6: the owner console's client. It talks to the appliance it was served from, with the owner's session
// cookie (HttpOnly, SameSite=Strict: owner_access.py) and never a bearer token, so the console can reach exactly what the
// owner may: /api/owner/... (sign-in, keys, the model screen, the console's reads) and the staff reads the owner is allowed
// (/api/conversations, /api/approvals). A change carries the page's own Origin, which the host checks.

export class ApiError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(path, {
    credentials: 'same-origin', ...init,
    headers: { Accept: 'application/json', ...(init.body ? { 'Content-Type': 'application/json' } : {}), ...init.headers },
  });
  if (!response.ok) {
    let detail = '';
    try {
      const body = await response.json();
      detail = typeof body?.detail === 'string' ? body.detail : '';
    } catch { /* no JSON body */ }
    throw new ApiError(response.status, detail);
  }
  if (response.status === 204) return undefined as T;
  return await response.json() as T;
}

const json = (body: unknown) => ({ method: 'POST', body: JSON.stringify(body) });

// --- owner access (step 3) -----------------------------------------------------------------------------------------

export type OwnerState = { set_up: boolean; signed_in: boolean; product?: string };
export type OwnerKey = { id: string; name: string; hint: string; created_at: string; revoked_at: string | null };
export type MadeKey = OwnerKey & { key: string };

export const owner = {
  state: () => call<OwnerState>('/api/owner/state'),
  setup: (code: string, passphrase: string) => call<OwnerState>('/api/owner/setup', json({ code, passphrase })),
  login: (passphrase: string) => call<{ signed_in: boolean }>('/api/owner/login', json({ passphrase })),
  logout: () => call<void>('/api/owner/logout', { method: 'POST' }),
  change: (current: string, next: string) => call<{ signed_in: boolean }>('/api/owner/passphrase', json({ current, new: next })),
  keys: () => call<{ keys: OwnerKey[] }>('/api/owner/keys'),
  createKey: (name: string) => call<MadeKey>('/api/owner/keys', json({ name })),
  revokeKey: (id: string) => call<void>(`/api/owner/keys/${encodeURIComponent(id)}`, { method: 'DELETE' }),
};

// --- the model screen (step 4) -------------------------------------------------------------------------------------

export type ProviderChoice = {
  id: string; label: string; wire: 'anthropic' | 'openai'; base_url: string | null; fixed_address: boolean;
  needs_key: boolean; key_set: boolean; key_hint: string | null; key_address: string | null;
};
export type ServedProvider = { name: string; wire: string; base_url: string; models: string[]; screen: boolean; key_set: boolean; key_hint: string | null };
export type ModelState = {
  catalog: ProviderChoice[]; roles: Record<string, string | null>; changeable_roles: string[]; providers: ServedProvider[];
  set_aside: Record<string, string> | null; restarting: boolean;
  /** The agent's own providers this appliance holds no key for: closed, so their calls are never sent. */
  keyless?: string[];
};
/** The live step also says how fast the model answered, sent as a run of the chosen role is sent. */
export type ProbeStep = { step: 'reach' | 'key' | 'live' | 'context'; ok: boolean; outcome: string; status: number | null;
  first_word_ms?: number; total_ms?: number; delivery?: 'stream' | 'burst'; thinking?: 'off' | 'low' | 'medium' | 'high';
  thinking_outcome?: 'accepted' | 'refused';
  /** The context step of a local Ollama model: the tokens the server gives it and the tokens the agent needs. */
  context_tokens?: number; required_tokens?: number };
export type RoleChange = { provider: string; model: string; base_url?: string; window?: number; max_output?: number;
  prices?: { input: string; output: string } };

export const models = {
  state: () => call<ModelState>('/api/owner/models'),
  setKey: (provider: string, key: string, base_url?: string) =>
    call<void>(`/api/owner/models/keys/${encodeURIComponent(provider)}`, { method: 'PUT', body: JSON.stringify({ key, ...(base_url ? { base_url } : {}) }) }),
  removeKey: (provider: string) => call<void>(`/api/owner/models/keys/${encodeURIComponent(provider)}`, { method: 'DELETE' }),
  test: (body: { provider: string; base_url?: string; key?: string; model?: string; live?: boolean; role?: string }) =>
    call<{ ok: boolean; steps: ProbeStep[] }>('/api/owner/models/test', json(body)),
  setRole: (role: string, body: RoleChange) =>
    call<{ role: string; model: string; restarting: boolean; tested_with_agent: boolean }>(
      `/api/owner/models/roles/${encodeURIComponent(role)}`, { method: 'PUT', body: JSON.stringify(body) }),
};

// --- the console's reads (step 5) ----------------------------------------------------------------------------------

export type Tokens = { input: number; cache_read: number; cache_write: number; output: number };
export type ConsoleEvent = {
  type: string; ts: string | null; run_id: string; seq: number; op_id: string | null; attempt_id: string | null;
  channel: Channel; conversation: string | null; facts: Record<string, unknown>;
};
export type Channel = 'widget' | 'api' | 'staff';
export type Overview = {
  window: { since: string; until: string; tz: string; unit: 'hour' | 'day' };
  runs: { total: number; by_status: Record<string, number>; by_channel: Partial<Record<Channel, number>> };
  conversations: { total: number; by_channel: Partial<Record<Channel, number>> };
  /** distinct callers of the chat page, widget and API in the window; the owner's own chats are not counted. */
  people?: number;
  model_calls: { total: number; by_purpose: Record<string, number> };
  embedding_calls: number;
  latency: { p50_ms: number | null; p95_ms: number | null; bins: number[] };
  tokens: Tokens;
  cost: { currency: string | null; settled: number; held: number; allocated_to_children: number; other_currencies: string[] };
  activity: { start: string; runs: number; model_calls: number; cost: number }[];
  budget: { day: string; currency: string | null; allowance: number; settled: number; held: number } | null;
  needs_you: { approvals_waiting: number; approvals_expired: number; unknown_writes: number; failed_runs: number; limit_reached_runs: number };
  ratings: { up: number; down: number; flag: number };
  last_activity: string | null;
  recent_events: ConsoleEvent[];
  events_cursor: string | null;
  serving: boolean;
};
export type Grouped = { key: string | null; model_calls: number; cost: number };
export type Usage = {
  window: { since: string; until: string; tz: string; days: number };
  currency: string | null; other_currencies: string[];
  daily: { day: string; model_calls: number; tokens: Tokens; cost: number }[];
  by_model: { model: string | null; model_calls: number; embedding_calls: number; cost: number; tokens: Tokens;
    avg_ms: number | null; p95_ms: number | null; cache_savings: number | null }[];
  by_role: Grouped[]; by_purpose: Grouped[]; by_channel: Grouped[];
  cache_savings: number;
  month: { start: string; cost: number; forecast: number; budget: number | null };
  costliest_conversations: { conversation: string | null; channel: Channel; runs: number; cost: number; last_active: string | null }[];
};
export type ToolRow = { tool: string; calls: number; reads: Record<string, number>; refused: number; writes: Record<string, number>;
  write_avg_ms: number | null; effect: string | null };
export type WaitingApproval = { approval_id: string; tool: string; run_id: string; created_at: string; expires_at: string };
export type Tools = {
  window: { since: string; until: string; days: number };
  tools: ToolRow[];
  approvals_waiting: WaitingApproval[];   // still waiting, the most urgent first
  approvals_expired: WaitingApproval[];   // their time ran out inside the window, the newest first
  unknown_writes: { op_id: string; tool: string; run_id: string; created_at: string; admitted_at: string | null }[];
  connections?: ConnectionKey[];          // the keys the agent needs entered here; absent from an older host
};
/**  (hosts/connection_keys.py): one key the owner enters on the agent. `entered` is null when the host cannot say. */
export type ConnectionKey = { ref: string; kind: 'http' | 'database' | 'smtp';
  purpose: 'shop' | 'connector' | 'tool' | 'mcp' | 'database' | 'mail'; name: string | null; entered: boolean | null };
export type RunTimeline = {
  run_id: string; root_run_id: string; parent_run_id: string | null; status: string; limit_reason: string | null;
  stop_reason: string | null; mode: string; created_at: string; channel: Channel; conversation: string | null;
  cost: { currency: string | null; settled: number; held: number; allocated_to_children: number; other_currencies: string[] };
  model_calls: number; events: ConsoleEvent[]; truncated: boolean;
};
export type Knowledge = {
  embedding_model: string | null;
  indexes: { name: string; model: string; dimensions: number; sources: number; by_kind: Record<string, number>;
    by_status: Record<string, number>; chunks: number; last_loaded_at: string | null }[];
  sources: { index: string; source_id: string; kind: string; source: string; status: string; fetched_at: string; chunks: number }[];
  sources_truncated: boolean;
  most_cited: { source_id: string; source: string | null; citations: number }[];
};
export type Quality = {
  window: { since: string; until: string; tz: string; days: number };
  ratings: { up: number; down: number; flag: number }; satisfaction: number | null;
  daily: { day: string; up: number; down: number; flag: number }[];
  review: { run_id: string; rating: 'down' | 'flag'; state: string; by: string; created_at: string; conversation: string | null;
    channel: Channel; untrusted_comment: string | null }[];
  tests: { cases: number; set_version: string | null; left_out: number; score: number | null } | null;
};
/** one answer the owner flagged or a visitor rated down, every text with names, emails and phone numbers removed: exactly
 * what the raised-answers file holds. */
export type FlagItem = { id: string; rating: 'flag' | 'down'; question: string; answer: string; right_answer: string | null;
  comment: string | null; at: string | null; conversation: string | null; channel: Channel; agent: string | null; spec_hash: string | null };
export type Channels = {
  declared: string[];
  chat_page: { path: string; title: string | null; language: string } | null;
  widget: { script_path: string; public_key: string; allowed_origins: string[]; session_ttl_s: number; scopes: string[] } | null;
  api: { chat_completions: string; models: string; timeout_s: number; owner_keys: number } | null;
  docs: string | null;
  limits: Record<string, number> | null;
};
export type BackupFile = {
  name: string; bytes: number; taken_at: string; kind: 'owner' | 'upgrade';
  from_revision: string | null; to_revision: string | null;
};
export type SystemState = {
  database: { bytes: number; revision: string | null };
  volume: { total: number; used: number; free: number } | null;
  backups: BackupFile[];
  last_restore: { backup: string; ok: boolean; at: string; reason?: string | null } | null;
  restore_asked: { backup: string; asked_at: string } | null;
  backing_up: boolean;
  version: string; spec_hash: string | null; started_at: string; serving: boolean;
  outbox: { unexported: number; oldest_age_s: number | null };
  product: string; agent: { name: string | null; title: string | null };
};

const query = (params: Record<string, string | number | undefined>) => {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) if (value !== undefined && value !== '') search.set(key, String(value));
  const text = search.toString();
  return text ? `?${text}` : '';
};

export const consoleApi = {
  overview: (hours: number, tz: string) => call<Overview>(`/api/owner/console/overview${query({ hours, tz })}`),
  usage: (days: number, tz: string) => call<Usage>(`/api/owner/console/usage${query({ days, tz })}`),
  usageCsv: (days: number, tz: string) => `/api/owner/console/usage.csv${query({ days, tz })}`,
  tools: (days: number) => call<Tools>(`/api/owner/console/tools${query({ days })}`),
  run: (runId: string) => call<RunTimeline>(`/api/owner/console/runs/${encodeURIComponent(runId)}`),
  knowledge: (days: number) => call<Knowledge>(`/api/owner/console/knowledge${query({ days })}`),
  quality: (days: number, tz: string) => call<Quality>(`/api/owner/console/quality${query({ days, tz })}`),
  channels: () => call<Channels>('/api/owner/console/channels'),
  // the owner's flag of one answer (with the right answer, a raised answer) and the file that goes to Agentogami.
  flag: (runId: string, rightAnswer: string | null) => call<{ status: 'flagged'; run_id: string; raised: boolean }>('/api/owner/console/flag',
    json({ run_id: runId, ...(rightAnswer ? { right_answer: rightAnswer } : {}) })),
  flags: () => call<{ items: FlagItem[]; count: number }>('/api/owner/console/flags'),
  flagsFile: () => '/api/owner/console/flags.jsonl',
  system: () => call<SystemState>('/api/owner/console/system'),
  // Step 8: the owner's own backups. The file is taken as a download, and a restore is asked for — the agent restarts
  // and the supervisor puts the backup back before it serves again.
  backup: () => call<BackupFile>('/api/owner/console/backups', { method: 'POST' }),
  backupFile: (name: string) => `/api/owner/console/backups/${encodeURIComponent(name)}`,
  restore: (name: string) => call<{ backup: string; restarting: boolean }>('/api/owner/console/restore',
    { method: 'POST', body: JSON.stringify({ backup: name }) }),
  events: (cursor: string | null) => `/api/owner/console/events${query({ after: cursor ?? undefined })}`,
};

// --- the staff reads the owner may use (05.58 conversations, 05.14 approvals) --------------------------------------

export type Visitor = { kind: 'signed' | 'not_signed' | 'none'; id: string | null };
export type ConversationRow = { session_id: string; started: string; last_active: string; channel: 'widget' | 'api' | 'test';
  language: 'fa' | 'en' | 'other'; turns: number; up: number; down: number; flag: number; visitor: Visitor; preview: string;
  /** the distinct tags the agent put on its answers, from its client's list (absent from an agent served before tags). */
  tags?: string[] | null };
/** one of the agent's conversation tags, as its spec has it. */
export type ConversationTag = { id: string; label: string; meaning: string };
export type Citation = { source_id: string; source: string; title?: string | null; url?: string | null };
export type Turn = { run_id: string; at: string; state: 'working' | 'waiting' | 'done' | 'failed'; question: string; answer: string;
  sources: Citation[]; ratings: { rating: 'up' | 'down' | 'flag'; giver: string; at: string; untrusted_comment: string | null }[] };
export type ConversationDetail = { session_id: string; started: string; last_active: string; channel: 'widget' | 'api' | 'test';
  language: string; visitor: Visitor; total_turns: number; truncated: boolean; turns: Turn[] };
export type PendingApproval = { approval_id: string; op_id: string; run_id: string; tool: string; description: string;
  status: string; revision: number; created_at: string; expires_at: string; allow_for_session: boolean };

export const staff = {
  conversations: (params: { q?: string; channel?: string; feedback?: string; tag?: string; cursor?: string }) =>
    call<{ items: ConversationRow[]; next_cursor: string | null; tag_list?: ConversationTag[] | null;
      tag_counts?: Record<string, number> | null }>(`/api/conversations${query(params)}`),
  conversation: (handle: string) => call<ConversationDetail>(`/api/conversations/${encodeURIComponent(handle)}`),
  approvals: () => call<PendingApproval[]>('/api/approvals'),
  decide: (approvalId: string, decision: 'approve' | 'deny', revision: number) =>
    call<unknown>(`/api/approvals/${encodeURIComponent(approvalId)}`, json({ decision, revision })),
};
