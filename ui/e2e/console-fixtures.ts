import type {
  Channels, ConsoleEvent, ConversationDetail, ConversationRow, FlagItem, Knowledge, ModelState, OwnerKey, Overview, PendingApproval, Quality,
  RunTimeline, SystemState, Tools, Usage,
} from '../src/console/api';

// Docker feature step 6: one appliance's console data, in the shapes the host answers (captured from a smoke appliance with
// the bakery agent, 2026-10-26, then given a busier day: an approval, a change with an unknown result, backups). Money is
// in micro-units of USD, as the host sends it.

export const NOW = Date.UTC(2026, 9, 26, 14, 0, 0);
const at = (minutesAgo: number) => new Date(NOW - minutesAgo * 60_000).toISOString();
const hourStart = (hoursAgo: number) => new Date(NOW - hoursAgo * 3_600_000).toISOString().slice(0, 13) + ':00:00';
const day = (daysAgo: number) => new Date(NOW - daysAgo * 86_400_000).toISOString().slice(0, 10);

// A day's turns, hour by hour: quiet at night, busy at lunch and in the evening.
const hourly = [1, 0, 0, 0, 1, 2, 4, 7, 9, 8, 11, 14, 12, 9, 8, 10, 13, 16, 12, 9, 6, 4, 3, 2, 5];
const tokens = (input: number, cacheRead: number, cacheWrite: number, output: number) =>
  ({ input, cache_read: cacheRead, cache_write: cacheWrite, output });

const event = (type: string, minutesAgo: number, run: number, seq: number, facts: Record<string, unknown> = {},
  channel: ConsoleEvent['channel'] = 'widget', conversation: string | null = 'cv_widget_1'): ConsoleEvent =>
  ({ type, ts: at(minutesAgo), run_id: `run_${run}`, seq, op_id: null, attempt_id: null, channel, conversation, facts });

export function overview(): Overview {
  const runs = hourly.reduce((sum, count) => sum + count, 0);
  return {
    window: { since: at(24 * 60), until: at(0), tz: 'UTC', unit: 'hour' },
    runs: { total: runs, by_status: { completed: runs - 3, failed: 1, limit_reached: 1, running: 1 }, by_channel: { widget: 98, api: 61, staff: 7 } },
    conversations: { total: 64, by_channel: { widget: 41, api: 19, staff: 4 } },
    people: 52,
    model_calls: { total: 231, by_purpose: { main: 214, retry: 9, fallback: 3, output_retry: 5 } },
    embedding_calls: 166,
    latency: { p50_ms: 2400, p95_ms: 7100, bins: [4, 38, 71, 52, 27, 14, 9, 7, 4, 2, 1, 2] },
    tokens: tokens(182_000, 941_000, 64_000, 58_400),
    cost: { currency: 'USD', settled: 3_412_000, held: 21_000, allocated_to_children: 0, other_currencies: [] },
    activity: hourly.map((count, index) => ({ start: hourStart(24 - index), runs: count, model_calls: Math.round(count * 1.4),
      cost: count * 20_500 })),
    budget: { day: day(0), currency: 'USD', allowance: 20_000_000, settled: 3_412_000, held: 21_000 },
    // The counts the host would compute from the rows below: two pending and live (one of them this role's), one expired.
    needs_you: { approvals_waiting: 2, approvals_expired: 1, unknown_writes: 1, failed_runs: 1, limit_reached_runs: 1 },
    ratings: { up: 23, down: 3, flag: 1 },
    last_activity: at(1),
    recent_events: [
      event('run.completed', 1, 41, 9), event('citation.emitted', 1, 41, 8, { source: 'bakery-faq.md' }),
      event('attempt.settled', 1, 41, 7, { usage: { input_tokens: 2100, output_tokens: 180 }, actual: 14_200, currency: 'USD' }),
      event('tool.audited', 2, 41, 5, { tool: 'search_knowledge', outcome: 'success' }), event('run.admitted', 2, 41, 1),
      event('approval.requested', 6, 40, 4, { tool: 'create_order' }, 'api', 'cv_api_7'),
      event('run.failed', 18, 39, 6, {}, 'api', 'cv_api_6'),
    ],
    events_cursor: 'cursor-1',
    serving: true,
  };
}

export function usage(days = 7): Usage {
  // The last day is the 24 hours the overview shows, so the two agree; the breakdowns below sum to the same money.
  const perDay = Array.from({ length: days }, (_, index) => index === days - 1 ? 231 : [140, 162, 155, 171, 120, 98][index % 6]);
  const daily = perDay.map((calls, index) => ({ day: day(days - 1 - index), model_calls: calls,
    tokens: tokens(calls * 790, calls * 4070, calls * 270, calls * 250), cost: calls * 14_800 }));
  const total = daily.reduce((sum, row) => sum + row.cost, 0);
  const share = (part: number) => Math.round(total * part);
  return {
    window: { since: at(days * 1440), until: at(0), tz: 'UTC', days }, currency: 'USD', other_currencies: [],
    daily,
    by_model: [
      { model: 'claude-sonnet-5-5', model_calls: 902, embedding_calls: 0, cost: share(0.88), tokens: tokens(170_000, 941_000, 64_000, 52_000),
        avg_ms: 2600, p95_ms: 7100, cache_savings: 2_540_000 },
      { model: 'claude-haiku-5-5', model_calls: 109, embedding_calls: 0, cost: share(0.08), tokens: tokens(12_000, 0, 0, 6_400),
        avg_ms: 900, p95_ms: 1600, cache_savings: 0 },
      { model: 'text-embedding-3-small', model_calls: 0, embedding_calls: 688, cost: total - share(0.88) - share(0.08),
        tokens: tokens(41_000, 0, 0, 0), avg_ms: 180, p95_ms: 320, cache_savings: null },
    ],
    by_role: [{ key: 'main', model_calls: 902, cost: share(0.88) }, { key: 'summarizer', model_calls: 109, cost: share(0.08) },
      { key: 'embedding', model_calls: 688, cost: total - share(0.88) - share(0.08) }],
    by_purpose: [{ key: 'main', model_calls: 952, cost: share(0.94) }, { key: 'retry', model_calls: 38, cost: share(0.03) },
      { key: 'fallback', model_calls: 9, cost: share(0.01) }, { key: 'output_retry', model_calls: 12, cost: total - share(0.94) - share(0.03) - share(0.01) }],
    by_channel: [{ key: 'widget', model_calls: 640, cost: share(0.59) }, { key: 'api', model_calls: 332, cost: share(0.36) },
      { key: 'staff', model_calls: 39, cost: total - share(0.59) - share(0.36) }],
    cache_savings: 2_540_000,
    month: { start: day(25), cost: total * 4, forecast: total * 5, budget: 620_000_000 },
    costliest_conversations: [
      { conversation: 'cv_api_6', channel: 'api', runs: 9, cost: 318_000, last_active: at(18) },
      { conversation: 'cv_widget_1', channel: 'widget', runs: 6, cost: 204_000, last_active: at(1) },
      { conversation: null, channel: 'staff', runs: 4, cost: 98_000, last_active: at(140) },
    ],
  };
}

export function tools(): Tools {
  return {
    window: { since: at(1440), until: at(0), days: 1 },
    tools: [
      { tool: 'search_knowledge', calls: 166, reads: { success: 161, no_effect_failure: 3, pending: 2 }, refused: 0, writes: {}, write_avg_ms: null, effect: 'read' },
      { tool: 'check_stock', calls: 22, reads: { success: 22 }, refused: 1, writes: {}, write_avg_ms: null, effect: 'read' },
      { tool: 'create_order', calls: 6, reads: {}, refused: 0, writes: { succeeded: 3, awaiting_approval: 2, unknown: 1 }, write_avg_ms: 840,
        effect: 'write_reconcilable' },
    ],
    // The console's own two lists (hosts/console.py read_tools): what still waits, the most urgent first, and what ran
    // out of time inside the window, the newest first.
    approvals_waiting: [
      { approval_id: 'apr_1', tool: 'create_order', run_id: 'run_40', created_at: at(6), expires_at: at(-54) },
      { approval_id: 'apr_3', tool: 'refund_order', run_id: 'run_38', created_at: at(25), expires_at: at(-35) },
    ],
    approvals_expired: [
      { approval_id: 'apr_2', tool: 'create_order', run_id: 'run_33', created_at: at(70), expires_at: at(10) },
    ],
    unknown_writes: [{ op_id: 'op_7f3a91c2', tool: 'create_order', run_id: 'run_29', created_at: at(200), admitted_at: at(199) }],
  };
}

/** `/api/approvals` (kernel/policy/decisions.py): the live ones this role may decide — never an expired row, and never
 * `apr_3`, which another role owns. */
export function approvals(): PendingApproval[] {
  return [
    { approval_id: 'apr_1', op_id: 'op_1', run_id: 'run_40', tool: 'create_order', status: 'pending', revision: 3, created_at: at(6),
      expires_at: at(-54), allow_for_session: false,
      description: 'Create an order for 2 sangak and 1 barbari, pickup Friday 9:00, for Sara (0912 555 0142).' },
  ];
}

export function knowledge(): Knowledge {
  return {
    embedding_model: 'openrouter:openai/text-embedding-3-small',
    indexes: [{ name: 'client-knowledge', model: 'text-embedding-3-small', dimensions: 1536, sources: 3, by_kind: { document: 2, page: 1 },
      by_status: { ready: 3 }, chunks: 48, last_loaded_at: at(30 * 60) }],
    sources: [
      { index: 'client-knowledge', source_id: 's1', kind: 'document', source: 'bakery-faq.md', status: 'ready', fetched_at: at(30 * 60), chunks: 21 },
      { index: 'client-knowledge', source_id: 's2', kind: 'document', source: 'price-list-autumn.pdf', status: 'ready', fetched_at: at(30 * 60), chunks: 15 },
      { index: 'client-knowledge', source_id: 's3', kind: 'page', source: 'https://nan-e-khoneh.example/about', status: 'ready', fetched_at: at(30 * 60), chunks: 12 },
    ],
    sources_truncated: false,
    most_cited: [{ source_id: 's1', source: 'bakery-faq.md', citations: 92 }, { source_id: 's2', source: 'price-list-autumn.pdf', citations: 41 },
      { source_id: 's3', source: 'https://nan-e-khoneh.example/about', citations: 7 }],
  };
}

export function quality(days = 7): Quality {
  const daily = Array.from({ length: days }, (_, index) => ({ day: day(days - 1 - index), up: [12, 15, 9, 18, 14, 11, 23][index % 7], down: [1, 0, 2, 1, 0, 1, 3][index % 7],
    flag: index === days - 1 ? 1 : 0 }));
  return {
    window: { since: at(days * 1440), until: at(0), tz: 'UTC', days },
    ratings: { up: 102, down: 8, flag: 1 }, satisfaction: 102 / 110, daily,
    review: [
      { run_id: 'run_39', rating: 'down', state: 'open', by: 'end_user', created_at: at(18), conversation: 'cv_api_6', channel: 'api',
        untrusted_comment: 'It did not tell me how to order a cake.' },
      { run_id: 'run_31', rating: 'flag', state: 'open', by: 'end_user', created_at: at(240), conversation: 'cv_widget_1', channel: 'widget', untrusted_comment: null },
    ],
    tests: { cases: 24, set_version: 'a91c2e7f30b4d5e6', left_out: 0, score: null },
  };
}

export function channels(): Channels {
  return {
    declared: ['authenticated_api', 'public_widget'],
    chat_page: { path: '/chat', title: 'Nan-e Khoneh Bakery', language: 'auto' },
    widget: { script_path: '/widget.js', public_key: 'aw0000example0000public', allowed_origins: ['https://nan-e-khoneh.example'],
      session_ttl_s: 43_200, scopes: ['knowledge.read', 'text.read'] },
    api: { chat_completions: '/v1/chat/completions', models: '/v1/models', timeout_s: 120, owner_keys: 1 },
    docs: null,
    limits: { window_s: 60, session: 10, messages: 20, completions: 30, feedback: 30 },
  };
}

export function system(): SystemState {
  return {
    database: { bytes: 48_200_000, revision: '0042' },
    volume: { total: 50_000_000_000, used: 6_100_000_000, free: 43_900_000_000 },
    // The two kinds the volume holds, under the names the host sends (appliance_backup.py): one the owner took, and
    // one the supervisor took before an upgrade changed the database.
    backups: [
      { name: '20261019T030000Z-from-0040-to-0041.dump', bytes: 41_000_000, taken_at: '20261019T030000Z', kind: 'upgrade', from_revision: '0040', to_revision: '0041' },
      { name: '20261025T030000Z-from-0041-to-0042.dump', bytes: 46_500_000, taken_at: '20261025T030000Z', kind: 'upgrade', from_revision: '0041', to_revision: '0042' },
      { name: '20261026T090000Z-backup.dump', bytes: 12_400_000, taken_at: '20261026T090000Z', kind: 'owner', from_revision: null, to_revision: null },
    ],
    last_restore: null, restore_asked: null, backing_up: false,
    version: '0.1.0', spec_hash: '9c2741fa3072e5b1', started_at: at(3 * 1440), serving: true,
    outbox: { unexported: 0, oldest_age_s: null },
    product: 'agentogami', agent: { name: 'answer-bakery-customers', title: 'Nan-e Khoneh Bakery' },
  };
}

export function models(): ModelState {
  return {
    catalog: [
      { id: 'anthropic', label: 'Anthropic (Claude)', wire: 'anthropic', base_url: 'https://api.anthropic.com', fixed_address: true, needs_key: true,
        key_set: false, key_hint: null, key_address: null },
      { id: 'openai', label: 'OpenAI', wire: 'openai', base_url: 'https://api.openai.com/v1', fixed_address: true, needs_key: true, key_set: true,
        key_hint: 'x9Qa', key_address: 'https://api.openai.com/v1' },
      { id: 'openrouter', label: 'OpenRouter', wire: 'openai', base_url: 'https://openrouter.ai/api/v1', fixed_address: true, needs_key: true,
        key_set: false, key_hint: null, key_address: null },
      { id: 'compatible', label: 'Another OpenAI-compatible API', wire: 'openai', base_url: null, fixed_address: false, needs_key: true, key_set: false,
        key_hint: null, key_address: null },
      { id: 'local', label: 'A local model (Ollama)', wire: 'openai', base_url: 'http://host.docker.internal:11434/v1', fixed_address: false,
        needs_key: false, key_set: false, key_hint: null, key_address: null },
    ],
    roles: { main: 'anthropic:claude-sonnet-5-5', summarizer: 'owner-openai:gpt-5-mini', embedding: 'openrouter:openai/text-embedding-3-small' },
    changeable_roles: ['main', 'summarizer'],
    providers: [
      { name: 'anthropic', wire: 'anthropic', base_url: 'https://gateway.example/anthropic', models: ['claude-sonnet-5-5'], screen: false, key_set: true, key_hint: null },
      { name: 'owner-openai', wire: 'openai', base_url: 'https://api.openai.com/v1', models: ['gpt-5-mini'], screen: true, key_set: true, key_hint: 'x9Qa' },
    ],
    set_aside: null, restarting: false,
  };
}

export function keys(): { keys: OwnerKey[] } {
  return { keys: [{ id: 'k1', name: 'Shop backend', hint: 'wC8s', created_at: at(3 * 1440), revoked_at: null }] };
}

const row = (id: string, channel: ConversationRow['channel'], preview: string, minutesAgo: number, patch: Partial<ConversationRow> = {}): ConversationRow =>
  ({ session_id: id, started: at(minutesAgo + 5), last_active: at(minutesAgo), channel, language: 'en', turns: 1, up: 0, down: 0, flag: 0,
    visitor: { kind: 'not_signed', id: id.slice(-8) }, preview, ...patch });

export function conversations(): { items: ConversationRow[]; next_cursor: string | null } {
  return { items: [
    row('cv_widget_1', 'widget', 'آیا نان سنگک دارید؟', 1, { language: 'fa', turns: 3, up: 2 }),
    row('cv_api_7', 'api', 'Please order 2 sangak for Friday morning', 6, { turns: 2 }),
    row('cv_api_6', 'api', 'Can I order a birthday cake?', 18, { down: 1 }),
    row('cv_widget_2', 'widget', 'What time do you open on Friday?', 52, { turns: 2, up: 1 }),
  ], next_cursor: null };
}

export function conversation(id: string): ConversationDetail {
  return {
    session_id: id, started: at(6), last_active: at(1), channel: 'widget', language: 'fa', visitor: { kind: 'not_signed', id: '86608649' },
    total_turns: 2, truncated: false,
    turns: [
      { run_id: 'run_40', at: at(6), state: 'done', question: 'آیا نان سنگک دارید؟', answer: 'بله، نان سنگک هر روز از ساعت ۷ صبح تازه پخته می‌شود.',
        sources: [{ source_id: 's1', source: 'bakery-faq.md' }], ratings: [{ rating: 'up', giver: 'end_user', at: at(5), untrusted_comment: null }] },
      { run_id: 'run_41', at: at(2), state: 'done', question: 'Can I order a birthday cake?', answer: 'I cannot take orders here. Please call 071-5555-0142.',
        sources: [], ratings: [{ rating: 'down', giver: 'end_user', at: at(1), untrusted_comment: 'It did not tell me how to order a cake.' }] },
    ],
  };
}

export function run(runId: string): RunTimeline {
  return {
    run_id: runId, root_run_id: runId, parent_run_id: null, status: 'completed', limit_reason: null, stop_reason: null, mode: 'work',
    created_at: at(6), channel: 'widget', conversation: 'cv_widget_1',
    cost: { currency: 'USD', settled: 14_200, held: 0, allocated_to_children: 0, other_currencies: [] }, model_calls: 1, truncated: false,
    events: [
      event('run.admitted', 6, 40, 1), event('attempt.admitted', 6, 40, 2, { purpose: 'main' }),
      event('tool.audited', 6, 40, 3, { tool: 'search_knowledge', outcome: 'success' }),
      event('citation.emitted', 6, 40, 4, { source: 'bakery-faq.md' }),
      event('attempt.settled', 5, 40, 5, { usage: { input_tokens: 2100, output_tokens: 180, cache_read_tokens: 1800 }, actual: 14_200, currency: 'USD' }),
      event('run.completed', 5, 40, 6),
    ],
  };
}

/** the Flags screen, as the host answers it: every text already without names, emails and phone numbers. */
export function flags(): { items: FlagItem[]; count: number } {
  const items: FlagItem[] = [
    { id: 'run_41', rating: 'flag', question: 'Can I order a birthday cake?', answer: 'I cannot take orders here. Please call [phone].',
      right_answer: 'Yes: order at least two days ahead on the order page or at the counter.', comment: 'It did not tell me how to order a cake.',
      at: at(1), conversation: 'cv_widget_1', channel: 'widget', agent: 'Bakery helper', spec_hash: null },
    { id: 'run_38', rating: 'down', question: 'سلام، من [name] هستم. ساعت کاری جمعه چیست؟', answer: 'جمعه‌ها تعطیل هستیم.',
      right_answer: null, comment: null, at: at(90), conversation: 'cv_widget_2', channel: 'widget', agent: 'Bakery helper', spec_hash: null },
  ];
  return { items, count: items.length };
}
