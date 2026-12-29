/**  / what the single build card shows, read from the build approval's description (the strict JSON the host
 * made with `BuildSpecDestination.describe` and the client's approval binds). This is display only: the original approval
 * stays the sole input to `decideApproval`.
 *
 * THE ONE PLACE the card's fields are located. Each field lists the paths to try, first match wins; a path is a list of
 * object keys from the root of the description. The host's contract (root, 2026-10-18) is `JSON.parse(description).card`:
 *   { purpose: string|null,
 *     audience: {value, allowed, default, revision, needed_by_design, rule, needs_client_choice}, profile: {… the same},
 *     knowledge_sources: [name], knowledge_tools: {tier, documents}|absent, connections: [name], connection_names: {module id: name}|absent, self_test_cap: {amount, currency, display}|null, per_run_budget: {amount, currency, display}|null,
 *     per_day_budget: {amount, currency, display}|null (absent on an older card) }
 * `pinned_knowledge`: `[name]`, the documents of `knowledge_sources` the agent carries whole in its prompt; absent when none is pinned.
 * `knowledge_search`: `{reason: 'default'|'too_long'}` or `{reason: 'chosen', why}`, how the agent reads its documents when the
 * platform decided it or the designer chose search; absent for an explicit pin list or an older card.
 * `changes`: `[{field, from, to, changed?}]`, what this build changes from the build approved before, each text whole; null or
 * absent for a first build. `changed` (of `connections`): `[{name, added?, removed?, at_once?, asks?}]`, a connection both builds have in
 * another version, with the names of its tools that are new, gone, now go through at once or are now confirmed each time.
 * `assumed`: `[line]`, the conditions and limits the designer put in the instructions that the client did not state; absent when
 * it listed none.
 * `assumed_contacts`: `[{kind: 'phone'|'email'|'web', value}]`, the contacts in the instructions that the client never gave and the agent's
 * knowledge does not hold, found by the host; shown as lines of the same list. Absent when there is none.
 * `tool_names`: `{tool id: name}`, what each connected tool is called, for every place of the card that holds its id; a tool that is not in
 * it is said by its id in words (`toolWords`). Absent when no tool has a name of its own, or on an older card.
 * `connection_tools`: `[{connection, runs: [tool], asks: [tool], visitors?: [tool]}]`, for each MCP server the client connected: the tools
 * that run without asking, those that ask every time and, on an agent for customers, the reads a website visitor can ask for;
 * `connection` is the name `connection_names` gives that server. Absent when no such server is in the build.
 * `needs_coverage` (RF-06): `{ items: [{id, need, kind, state, covered_by?, unmatched?, available?}] }`, how the draft covers each recorded need, derived
 * by the host from the needs file and the draft (never from what the brain says); `null`/absent for an older workspace.
 * `autopilot` (RF-21): `{on, rounds, revision}`, the window the approval authorizes; absent on a card made before it.
 * `checks`: `{ items: [{kind, name, operation?, title?, state, fact?, reason?}] }`, per query, connector operation, custom tool and
 * send_email whether the platform's own try record shows it tried (`fact`: rows, HTTP status, tests) or checked but not runnable here
 * (`reason` code); absent for a draft with none of them. a custom tool's item also has `tool: {purpose, inputs: [{name, type,
 * required}], returns, pure, code_hash}`, what the client approves of it.
 * `visitors`: `{public: [name], lookups: [{name, by: [detail], single, fields: [field]}], signed: [name], team: [name], shows: [{name,
 * fields}]}`, who can ask for each read of a customer agent, and which fields it gives when it gives chosen ones only.
 * `retires`: `[{question, quote, blank}]`, the current test questions the new design makes wrong and those that leave a blank to fill in (`blank`), which this approval also retires; `quote` is
 * the client's sentence a question was written from, empty when it was written from none.
 * `actions`: `[{name, runs: 'at_once'|'asks'|'unanswered', said?, asked?, answered?, own_words?, chose?, changes_by_its_server?, limit?, limit_each?}]`, how each action that changes something runs, by the
 * client's own answer (`said`; `chose`: an option he picked on a question card, so his choice and not his sentence; `asked`: the Brain's question, which he answered unless `answered` is false: then it only came before his words); `limit`: how many go through in an hour for all website visitors together, `limit_each`: for one of them. Absent when the agent has none, or an older card.
 * If the host moves a field, change that one line and nothing else. A field that is not there is `null` and the card draws
 * nothing for it: no value is ever made up. */
import type { ChangeValue } from './changeDiff';

const card = 'card';
export const buildCardPaths = {
  workspaceId: [['workspace_id'], [card, 'workspace_id']],
  purpose: [[card, 'purpose']],
  assumed: [[card, 'assumed']],
  assumedContacts: [[card, 'assumed_contacts']],
  changes: [[card, 'changes']],
  retires: [[card, 'retires']],
  audience: [[card, 'audience']],
  profile: [[card, 'profile']],
  knowledgeSources: [[card, 'knowledge_sources']],
  knowledgeTools: [[card, 'knowledge_tools']],
  pinnedKnowledge: [[card, 'pinned_knowledge']],
  knowledgeSearch: [[card, 'knowledge_search']],
  connections: [[card, 'connections']],
  connectionNames: [[card, 'connection_names']],
  connectionTools: [[card, 'connection_tools']],
  toolNames: [[card, 'tool_names']],
  selfTestCap: [[card, 'self_test_cap']],
  selfTestUsual: [[card, 'self_test_usual']],
  selfTestFollows: [[card, 'self_test_follows']],
  perRunBudget: [[card, 'per_run_budget']],
  perDayBudget: [[card, 'per_day_budget']],
  selfTestRigour: [[card, 'self_test_rigour']],
  visitorDocuments: [[card, 'visitor_documents']],
  needsCoverage: [[card, 'needs_coverage']],
  autopilot: [[card, 'autopilot']],
  checks: [[card, 'checks']],
  visitors: [[card, 'visitors']],
  actions: [[card, 'actions']],
  conversationTags: [[card, 'conversation_tags']],
} as const satisfies Record<string, ReadonlyArray<ReadonlyArray<string>>>;

/** `public`: any website visitor; `lookups`: one record, by the details the visitor gives (`single`: one identifier); `signed`: a signed-in
 * visitor's own; `team`: staff only. `fields` and `shows`: what a read gives when it gives chosen fields only. */
export type VisitorLines = { public: string[]; lookups: { name: string; by: string[]; single: boolean; fields: string[] }[]; signed: string[];
  team: string[]; shows: { name: string; fields: string[] }[] };
export type AudienceValue = 'customer' | 'internal';
export type ProfileValue = 'assist' | 'act' | 'operator';
/** A choice the client can change. `allowed` is what may be chosen (empty: nothing to choose, the value is only shown).
 * `isDefault` is true while nobody has chosen it yet (the host's default, no actor on the record); the card says so. */
export type BuildChoice<Value extends string> = {
  value: Value; allowed: readonly Value[]; revision: number | null; isDefault: boolean;
  /** The design, not the client, set this over an untouched default (the card says "Needed by this design" instead of "default"),
   * with the host's validation `rule` that needed it. */
  neededByDesign: boolean; rule: string | null;
  /** Only for an internal audience the design forced: the card cannot be approved until the client selects it themselves. */
  needsClientChoice: boolean;
  /** S2 / the host's own plain words for a value that is derived, not chosen (an agent that runs code in its own private
   * sandbox is built as `operator`; the card shows those words and offers no choice). Absent for every other choice. */
  words?: string;
};
/** RF-06: the host's own verdict on one recorded need. `covered_by` names the tools that cover a live-data or action need, or the documents a knowledge need is answered from; `unmatched`
 * the tools the brain named that the draft does not have; `available` the tools the draft has when none was named. */
export type NeedState = 'covered' | 'by_instructions' | 'from_documents' | 'not_built' | 'not_linked' | 'not_classified';
export type NeedCoverage = { id: string; need: string; kind: 'live_data' | 'action' | 'knowledge' | 'behavior' | null; state: NeedState;
  coveredBy: string[]; unmatched: string[]; available: string[] };
/** one part of the draft and what the platform's record of its try says. */
export type CheckKind = 'named_query' | 'connector' | 'custom_tool' | 'email' | 'free_sql';
export type CheckState = 'tried' | 'cannot_run_here' | 'untried';
/** what the client approves of a custom tool on the build card: its purpose, typed inputs and output, whether it is pure
 * (computes only on its arguments), and the sha256 of its exact code. */
export type BuildTool = { purpose: string | null; inputs: { name: string; type: string; required: boolean }[];
  returns: string | null; pure: boolean; codeHash: string | null };
export type BuildCheck = { kind: CheckKind; name: string; title: string | null; operation: string | null; state: CheckState;
  rows: number | null; tries: { all: number; withRows: number } | null; status: number | null; tests: boolean; reason: string | null; tool: BuildTool | null };
export type ConnectionChange = { name: string; added: string[]; removed: string[]; atOnce: string[]; asks: string[] };
export type BuildChange = { field: string; from: ChangeValue; to: ChangeValue; changed: ConnectionChange[] };
export type ConnectionTools = { host: string | null; runs: string[]; asks: string[]; visitors: string[] | null };
/** an action that changes something: it goes through at once on the client's word, or a person confirms each call (`unanswered`: nobody said). */
export type CardAction = { name: string; runs: 'at_once' | 'asks' | 'unanswered'; said: string | null; asked: string | null; answered: boolean; ownWords: boolean; chose: boolean; byServer: boolean;
  /** calls an hour: all website visitors together, and one visitor. */
  limit: { all: number; each: number } | null };
export type RetiredTest = { question: string; quote: string | null; blank: boolean };
export type AssumedContact = { kind: 'phone' | 'email' | 'web'; value: string };
export type BuildCardView = {
  workspaceId: string | null;
  purpose: string | null;
  /** what the designer assumed (the client did not state it), one line each, in the host's order; null when it listed none. */
  assumed: string[] | null;
  /** the contacts in the instructions that nobody gave, in the order they stand there; null when there is none. */
  assumedContacts: AssumedContact[] | null;
  /** each changed part of a rebuild with its whole before and after, in the host's order; null for a first build. */
  changes: BuildChange[] | null;
  /** the test questions this build retires, each with the person's own words it was written from; null when it retires none. */
  retires: RetiredTest[] | null;
  audience: BuildChoice<AudienceValue> | null;
  profile: BuildChoice<ProfileValue> | null;
  knowledgeSources: string[] | null;
  /** R7b: the reading tools the agent's knowledge gets and how many documents it reads (a website is one); null for an agent approved before. */
  knowledgeTools: { tier: 'basic' | 'full'; documents: number } | null;
  /** the documents always in front of the agent (pinned whole in its prompt); null when none is pinned (the card reads as before). */
  pinnedKnowledge: string[] | null;
  /** carried whole by the platform's default, searched because too long, or searched by the designer's choice with its reason. */
  knowledgeSearch: { reason: 'default' | 'too_long' } | { reason: 'chosen'; why: string } | null;
  connections: string[] | null;
  /** what the person called each connection module of `connections` and of the changes, by its id; empty when the host sent none. */
  connectionNames: Record<string, string>;
  /** per connected server, by its shown name: the host its address names (null from an older host), which tools run without asking, which ask first, and which a website visitor can use
   * (null when the agent is not for customers). */
  connectionTools: Record<string, ConnectionTools>;
  /** what each connected tool is called, by its id; empty when the host sent none. */
  toolNames: Record<string, string>;
  /** the client's conversation tags this build compiles in (`[{id, label, meaning}]`), their names; absent when none. */
  conversationTags: { label: string; meaning: string | null }[] | null;
  /** The self-test spending limit in whole currency units, as a decimal string ("1.00"), with its currency. */
  selfTestCap: { amount: string | null; currency: string; display: string | null } | null;
  /** what a self-test of this size usually costs (an observed estimate, shown only); null when the host does not know it. */
  selfTestUsual: { amount: string | null; currency: string; display: string | null } | null;
  /** false when the host says no self-test can run on this agent, so the card promises none; true for any older card. */
  selfTestFollows: boolean;
  /** What one answer of the built agent may spend (one message and its reply), as the host shows money ("USD 0.10"). */
  perRunBudget: { display: string } | null;
  /** what the agent may spend in a day (a setting with a default: the server's own day limit); null on a card without one */
  perDayBudget: { display: string } | null;
  /** P116: only when the client asked for thorough testing (every build runs the whole test set), with their own words. Standard is
   * the default and is never drawn. */
  selfTestRigour: { value: 'thorough'; fromWords: string | null; ownWords: boolean; chose: boolean } | null;
  /** Only when the client's own words say the people chatting attach documents: the live chat takes them from Go live, with those
   * words. Never drawn otherwise. */
  visitorDocuments: { value: 'on'; fromWords: string | null; ownWords: boolean; chose: boolean } | null;
  /** RF-06: every recorded need after the purpose and how the draft covers it; null when the host sent none (an older workspace). */
  needsCoverage: NeedCoverage[] | null;
  /** RF-21: the autopilot window this approval authorizes (on with its rounds, or off) and the choice's revision; null on an older card. */
  autopilot: { on: boolean; rounds: number | null; revision: number;
    /** Review finding 10: this card follows the designer's own fixing rounds: how many, and whether the result was measured on these exact
     * instructions (then `passed` of `of`). Absent on any other card. */
    origin?: { rounds: number; measured: boolean; passed: number | null; of: number | null; failed: number | null; couldNotRun: number } } | null;
  /** what was tried before it is added; null when the host sent none (a draft without queries, connectors or tools, or an older card). */
  checks: BuildCheck[] | null;
  /** On a customer agent, who can ask for each of its reads, by their plain names (display only); null when the host sent none. */
  visitors: VisitorLines | null;
  /** how each action that changes something runs; null when the host sent none (then a server's own `asks` are shown). */
  actions: CardAction[] | null;
};

const record = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);
const MAX_TEXT = 4000;

function find(description: Record<string, unknown>, paths: ReadonlyArray<ReadonlyArray<string>>): unknown {
  for (const path of paths) {
    let at: unknown = description;
    for (const key of path) at = record(at) ? at[key] : undefined;
    if (at !== undefined && at !== null) return at;
  }
  return undefined;
}

const text = (value: unknown, max = MAX_TEXT) => typeof value === 'string' && value.trim() !== '' && value.length <= max ? value : null;

/** A list of names. An entry is a string, or an object with a `name` (the host's source records); anything else is dropped. */
function names(value: unknown): string[] | null {
  if (!Array.isArray(value) || value.length > 200) return null;
  const found = value.map(item => text(item, 200) ?? (record(item) ? text(item.name, 200) : null));
  return [...new Set(found.filter((item): item is string => item !== null))];
}

/** `{module id: name}` as sent; an entry that is not a short text is dropped. */
export function connectionNamesOf(value: unknown): Record<string, string> {
  if (!record(value)) return {};
  return Object.fromEntries(Object.entries(value).slice(0, 200).flatMap(([id, name]) => { const given = text(name, 200); return given === null ? [] : [[id, given]]; }));
}

/** the tools of each connected server as sent. An entry that is not well formed is dropped whole: half a list would say that a tool
 * does not ask, or does not exist, when the host said otherwise. */
function connectionToolsOf(value: unknown): BuildCardView['connectionTools'] {
  if (!Array.isArray(value) || value.length > 200) return {};
  const tools = (list: unknown) => Array.isArray(list) && list.length <= 200 && list.every(item => text(item, 200) !== null) ? list as string[] : null;
  return Object.fromEntries(value.flatMap(item => {
    const name = record(item) ? text(item.connection, 200) : null;
    if (!record(item) || name === null) return [];
    const runs = tools(item.runs), asks = tools(item.asks), visitors = item.visitors === undefined ? null : tools(item.visitors);
    return runs === null || asks === null || (visitors === null && item.visitors !== undefined) ? [] : [[name, { host: text(item.host, 253), runs, asks, visitors }]];
  }));
}

/** the tags as sent, each `{label, meaning}`; an entry of another shape is dropped. */
function tagsOf(value: unknown): BuildCardView['conversationTags'] {
  if (!Array.isArray(value) || value.length > 30) return null;
  const found = value.flatMap(item => {
    const label = record(item) ? text(item.label, 60) : null;
    return label && record(item) ? [{ label, meaning: text(item.meaning, 300) }] : [];
  });
  return found.length ? found : null;
}

/** lines of text in the host's order (each at most 500 characters, the designer's own bound); null when there are none. */
function lines(value: unknown): string[] | null {
  if (!Array.isArray(value) || value.length > 50) return null;
  const found = value.map(item => text(item, 500)).filter((item): item is string => item !== null);
  return found.length ? found : null;
}

function contactsOf(value: unknown): AssumedContact[] | null {
  if (!Array.isArray(value)) return null;
  const found = value.flatMap(item => {
    const contact = record(item) && ['phone', 'email', 'web'].includes(String(item.kind)) ? text(item.value, 5000) : null;
    return contact ? [{ kind: (item as AssumedContact).kind, value: contact }] : [];
  });
  return found.length ? found : null;
}

function changeValue(value: unknown): ChangeValue | undefined {
  if (value === null || typeof value === 'number' || typeof value === 'boolean') return value;
  if (typeof value === 'string') return value.length <= 100_000 ? value : undefined;
  if (Array.isArray(value) && value.length <= 200 && value.every(item => typeof item === 'string')) return value as string[];
  return undefined;
}

/** what changed inside each connection, as sent; one without a name is dropped. */
function connectionChangesOf(value: unknown): ConnectionChange[] {
  if (!Array.isArray(value)) return [];
  return value.slice(0, 200).flatMap(item => {
    const name = record(item) ? text(item.name, 200) : null;
    if (!record(item) || name === null) return [];
    const list = (field: unknown) => Array.isArray(field) ? field.slice(0, 200).flatMap(entry => text(entry, 300) ?? []) : [];
    return [{ name, added: list(item.added), removed: list(item.removed), atOnce: list(item.at_once), asks: list(item.asks) }];
  });
}

/** the changes as sent; an entry whose field or values are not of these shapes is dropped (never made up). */
function changesOf(value: unknown): BuildChange[] | null {
  if (!Array.isArray(value) || value.length > 50) return null;
  const found = value.flatMap(item => {
    if (!record(item) || typeof item.field !== 'string' || item.field === '') return [];
    const from = changeValue(item.from), to = changeValue(item.to);
    return from === undefined || to === undefined ? [] : [{ field: item.field, from, to, changed: connectionChangesOf(item.changed) }];
  });
  return found.length ? found : null;
}

/** every question as sent: the approval retires them all, so a question that cannot be read stays a line (it is never left out). */
function retiresOf(value: unknown): RetiredTest[] | null {
  if (!Array.isArray(value) || value.length === 0) return null;
  return value.map(item => ({ question: (record(item) ? text(item.question, 5000) : null) ?? '…', quote: record(item) ? text(item.quote, 5000) : null,
    blank: record(item) && item.blank === true }));
}

function knowledgeSearchOf(value: unknown): BuildCardView['knowledgeSearch'] {
  if (!record(value)) return null;
  if (value.reason === 'default' || value.reason === 'too_long') return { reason: value.reason };
  const why = value.reason === 'chosen' ? text(value.why, 500) : null;
  return why ? { reason: 'chosen', why } : null;
}

function knowledgeToolsOf(value: unknown): BuildCardView['knowledgeTools'] {
  if (!record(value) || (value.tier !== 'basic' && value.tier !== 'full')) return null;
  const documents = value.documents;
  return typeof documents === 'number' && Number.isSafeInteger(documents) && documents >= 1 && documents <= 1000 ? { tier: value.tier, documents } : null;
}

function choice<Value extends string>(field: unknown, known: readonly Value[]): BuildChoice<Value> | null {
  const isKnown = (item: unknown): item is Value => typeof item === 'string' && (known as readonly string[]).includes(item);
  if (!record(field) || !isKnown(field.value)) return null;
  const chosen = field.value;
  const revision = Number.isInteger(field.revision) ? field.revision as number : null;
  // The host's list of what may be chosen. One value or none: nothing to choose, the value is only shown.
  const allowed = Array.isArray(field.allowed) ? [...new Set(field.allowed.filter(isKnown))] : [];
  return { value: chosen, allowed: allowed.length > 1 && allowed.includes(chosen) ? allowed : [], revision, isDefault: field.default === true,
    neededByDesign: field.needed_by_design === true, rule: typeof field.rule === 'string' && field.rule.length <= 100 ? field.rule : null,
    needsClientChoice: field.needs_client_choice === true,
    ...(text(field.words, 500) === null ? {} : { words: text(field.words, 500) as string }) };
}

/** The host's own words for the cap ("USD 1.00") when it sends them, else the cap from `Cost` (integer micro-units, 1_000_000 =
 * 1.00) as a decimal with at least two places. A bare number is not read: its unit would be a guess. */
function capOf(value: unknown): BuildCardView['selfTestCap'] {
  if (!record(value) || typeof value.currency !== 'string' || !/^[A-Z]{3}$/.test(value.currency)) return null;
  const display = text(value.display, 40);
  if (typeof value.amount !== 'number' || !Number.isSafeInteger(value.amount) || value.amount < 0) return display === null ? null : { amount: null, currency: value.currency, display };
  const fraction = String(value.amount % 1_000_000).padStart(6, '0').replace(/0+$/, '').padEnd(2, '0');
  return { amount: `${Math.floor(value.amount / 1_000_000)}.${fraction}`, currency: value.currency, display };
}

function perRunOf(value: unknown): BuildCardView['perRunBudget'] {
  const display = record(value) ? text(value.display, 120) : null;
  return display === null ? null : { display };
}

/** Whether the words are the client's own (the host found them among his messages), and whether he picked them on a question card. */
const whose = (value: Record<string, unknown>) => ({ ownWords: value.own_words === true, chose: value.own_words === true && value.chose === true });

function rigourOf(value: unknown): BuildCardView['selfTestRigour'] {
  return record(value) && value.value === 'thorough' ? { value: 'thorough', fromWords: text(value.from_words, 500), ...whose(value) } : null;
}

function visitorDocumentsOf(value: unknown): BuildCardView['visitorDocuments'] {
  return record(value) && value.value === 'on' ? { value: 'on', fromWords: text(value.from_words, 500), ...whose(value) } : null;
}

const NEED_STATES: readonly NeedState[] = ['covered', 'by_instructions', 'from_documents', 'not_built', 'not_linked', 'not_classified'];
const NEED_KINDS = ['live_data', 'action', 'knowledge', 'behavior'] as const;

/** The host's audit lines. An entry with an unknown state or no text is dropped, never guessed; a list with nothing left is null. */
function needsCoverageOf(value: unknown): NeedCoverage[] | null {
  const list = record(value) && Array.isArray(value.items) && value.items.length <= 300 ? value.items : null;
  if (list === null) return null;
  const strings = (item: unknown) => Array.isArray(item) ? item.map(entry => text(entry, 200)).filter((entry): entry is string => entry !== null).slice(0, 10) : [];
  const found = list.flatMap((item): NeedCoverage[] => {
    if (!record(item)) return [];
    const need = text(item.need, 400), id = text(item.id, 20);
    const state = NEED_STATES.find(known => known === item.state);
    if (need === null || id === null || state === undefined) return [];
    const kind = NEED_KINDS.find(known => known === item.kind) ?? null;
    return [{ id, need, kind, state, coveredBy: strings(item.covered_by), unmatched: strings(item.unmatched), available: strings(item.available) }];
  });
  return found.length ? found : null;
}

function autopilotOf(value: unknown): BuildCardView['autopilot'] {
  if (!record(value) || typeof value.on !== 'boolean' || !Number.isSafeInteger(value.revision)) return null;
  const rounds = Number.isSafeInteger(value.rounds) && (value.rounds as number) > 0 ? value.rounds as number : null;
  const whole = (field: unknown) => Number.isSafeInteger(field) && (field as number) >= 0 ? field as number : null;
  const origin = record(value.origin) && whole(value.origin.rounds) && typeof value.origin.measured === 'boolean'
    ? { rounds: whole(value.origin.rounds)!, measured: value.origin.measured, passed: whole(value.origin.passed), of: whole(value.origin.of),
      failed: whole(value.origin.failed), couldNotRun: whole(value.origin.could_not_run) ?? 0 } : undefined;
  return { on: value.on && rounds !== null, rounds, revision: value.revision as number, ...(origin ? { origin } : {}) };
}

const CHECK_KINDS: readonly CheckKind[] = ['named_query', 'connector', 'custom_tool', 'email', 'free_sql'];
const CHECK_STATES: readonly CheckState[] = ['tried', 'cannot_run_here', 'untried'];

function visitorsOf(value: unknown): VisitorLines | null {
  if (!record(value)) return null;
  const words = (list: unknown) => Array.isArray(list) ? list.slice(0, 100).flatMap(item => text(item, 300) ?? []) : [];
  const lookups = (Array.isArray(value.lookups) ? value.lookups.slice(0, 100) : []).flatMap((item: unknown) => {
    const name = record(item) ? text(item.name, 300) : null, by = record(item) ? words(item.by) : [];
    // a lookup is drawn also when what the visitor gives is not named: the client must see every read a visitor can call
    return name === null ? [] : [{ name, by, single: record(item) && item.single === true, fields: record(item) ? words(item.fields) : [] }];
  });
  const shows = (Array.isArray(value.shows) ? value.shows.slice(0, 100) : []).flatMap((item: unknown) => {
    const name = record(item) ? text(item.name, 300) : null, fields = record(item) ? words(item.fields) : [];
    return name === null || fields.length === 0 ? [] : [{ name, fields }];
  });
  const found = { public: words(value.public), lookups, signed: words(value.signed), team: words(value.team), shows };
  return found.public.length || found.lookups.length || found.signed.length || found.team.length ? found : null;
}

/** the actions as sent; one without a name or with an unknown `runs` is dropped, never guessed. */
function actionsOf(value: unknown): CardAction[] | null {
  if (!Array.isArray(value)) return null;
  const found = value.slice(0, 1000).flatMap((item: unknown): CardAction[] => {
    const name = record(item) ? text(item.name, 300) : null;
    if (!record(item) || name === null || (item.runs !== 'at_once' && item.runs !== 'asks' && item.runs !== 'unanswered')) return [];
    const count = (value: unknown) => Number.isSafeInteger(value) && (value as number) > 0 ? value as number : null;
    const all = count(item.limit), each = count(item.limit_each), limit = all !== null && each !== null ? { all, each } : null;
    return [{ name, runs: item.runs, said: text(item.said, 1000), asked: text(item.asked, 1000), answered: item.answered !== false, ...whose(item), byServer: item.changes_by_its_server === true, limit }];
  });
  return found.length ? found : null;
}

const IDENTIFIER = /^[a-z][a-z0-9_]{0,63}$/;
/** the host's description of a custom tool; a field it did not send, or one that is not well formed, is left out. */
function toolOf(value: unknown): BuildTool | null {
  if (!record(value)) return null;
  const inputs = Array.isArray(value.inputs) ? value.inputs.slice(0, 50).flatMap(item => record(item)
    && typeof item.name === 'string' && IDENTIFIER.test(item.name) && typeof item.type === 'string' && IDENTIFIER.test(item.type)
    ? [{ name: item.name, type: item.type, required: item.required === true }] : []) : [];
  const returns = typeof value.returns === 'string' && IDENTIFIER.test(value.returns) ? value.returns : null;
  const codeHash = typeof value.code_hash === 'string' && /^sha256:[0-9a-f]{64}$/.test(value.code_hash) ? value.code_hash : null;
  return { purpose: text(value.purpose, 300), inputs, returns, pure: value.pure === true, codeHash };
}

/** The host's check lines. An entry with an unknown kind or state, or no name, is dropped; a list with nothing left is null. */
function checksOf(value: unknown): BuildCheck[] | null {
  const list = record(value) && Array.isArray(value.items) && value.items.length <= 300 ? value.items : null;
  if (list === null) return null;
  const whole = (field: unknown) => Number.isSafeInteger(field) && (field as number) >= 0 ? field as number : null;
  const triesOf = (fact: Record<string, unknown>) => {   // a query tried more than once: how many of its tries returned rows
    const all = whole(fact.tries), withRows = whole(fact.with_rows);
    return all !== null && withRows !== null && all > 1 && withRows <= all ? { all, withRows } : null;
  };
  const found = list.flatMap((item): BuildCheck[] => {
    if (!record(item)) return [];
    const kind = CHECK_KINDS.find(known => known === item.kind), state = CHECK_STATES.find(known => known === item.state);
    const name = text(item.name, 200);
    if (kind === undefined || state === undefined || name === null) return [];
    const fact = record(item.fact) ? item.fact : {};
    const reason = typeof item.reason === 'string' && /^[a-z][a-z0-9_]{0,47}$/.test(item.reason) ? item.reason : null;
    return [{ kind, name, title: text(item.title, 200), operation: text(item.operation, 200), state, rows: whole(fact.rows), tries: triesOf(fact), status: whole(fact.status),
      tests: fact.tests === 'passed', reason, tool: kind === 'custom_tool' ? toolOf(item.tool) : null }];
  });
  return found.length ? found : null;
}

export function readBuildCard(description: Record<string, unknown>): BuildCardView {
  const at = (key: keyof typeof buildCardPaths) => find(description, buildCardPaths[key]);
  return {
    workspaceId: text(at('workspaceId'), 200),
    purpose: text(at('purpose')),
    assumed: lines(at('assumed')),
    assumedContacts: contactsOf(at('assumedContacts')),
    changes: changesOf(at('changes')),
    retires: retiresOf(at('retires')),
    audience: choice<AudienceValue>(at('audience'), ['customer', 'internal']),
    profile: choice<ProfileValue>(at('profile'), ['assist', 'act', 'operator']),
    knowledgeSources: names(at('knowledgeSources')),
    knowledgeTools: knowledgeToolsOf(at('knowledgeTools')),
    pinnedKnowledge: names(at('pinnedKnowledge')),
    knowledgeSearch: knowledgeSearchOf(at('knowledgeSearch')),
    connections: names(at('connections')),
    connectionNames: connectionNamesOf(at('connectionNames')),
    connectionTools: connectionToolsOf(at('connectionTools')),
    toolNames: connectionNamesOf(at('toolNames')),
    conversationTags: tagsOf(at('conversationTags')),
    selfTestCap: capOf(at('selfTestCap')),
    selfTestUsual: capOf(at('selfTestUsual')),
    selfTestFollows: at('selfTestFollows') !== false,
    perRunBudget: perRunOf(at('perRunBudget')),
    perDayBudget: perRunOf(at('perDayBudget')),
    selfTestRigour: rigourOf(at('selfTestRigour')),
    visitorDocuments: visitorDocumentsOf(at('visitorDocuments')),
    needsCoverage: needsCoverageOf(at('needsCoverage')),
    autopilot: autopilotOf(at('autopilot')),
    checks: checksOf(at('checks')),
    visitors: visitorsOf(at('visitors')),
    actions: actionsOf(at('actions')),
  };
}
