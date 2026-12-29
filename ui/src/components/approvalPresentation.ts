import type { PendingApprovalView } from '../api/generated';
import { readBuildCard } from './buildCardFields';

const record = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

// Adapted from Hermes@0a374d167 approval.tsx:ApprovalCard (lines 285–295)
// and OpenClaw@c074824a exec-approval-card.ts:summarizeScopeLabel:
// separate the action from typed, useful details. This projection is display only;
// the original approval remains the sole input to decideApproval.
const text = (value: unknown, max: number): value is string => typeof value === 'string' && value.length > 0 && value.length <= max;
const list = (value: unknown, max: number, each: number): value is string[] =>
  Array.isArray(value) && value.length <= max && value.every(item => text(item, each));

/** 05.38 / , a task that may reach an outside host with a stored credential shows exactly what it is
 * approved for: the goal, each host:port, the credentials by NAME (a value is never in a card), the package index and the
 * end time. This reads the typed execution scope of the pending approval for display only; the original approval stays
 * the sole input to decideApproval. Anything that is not a well-formed scope falls back to the plain description. */
export function databaseScope(approval: Pick<PendingApprovalView, 'tool' | 'args'>) {
  if (approval.tool !== 'create_task' && approval.tool !== 'revise_task') return null;
  const scope = record(approval.args) ? approval.args.execution_scope : undefined;
  if (!record(scope) || !text(scope.goal, 2000) || !list(scope.egress_hosts, 16, 260) || !list(scope.credential_refs, 16, 130)
    || !text(scope.expires_at, 40) || !(scope.package_index === null || scope.package_index === undefined || text(scope.package_index, 300))) return null;
  if (scope.egress_hosts.length === 0 && scope.credential_refs.length === 0) return null;
  return { goal: scope.goal, hosts: scope.egress_hosts, refs: scope.credential_refs, expires: scope.expires_at,
    packageIndex: typeof scope.package_index === 'string' ? scope.package_index : null };
}

/** M2 (e2e lane B, 1.5a2): a task that reaches nothing outside (no host, no credential) used to show only "this action". It now
 * shows what is being approved in plain words, read from the args the card already has: the goal, what counts as done, and,
 * when the args carry an execution scope, that it may reach nothing outside. Anything not well formed is left out; a task
 * with no readable goal keeps the plain card. Display only, as above: the original approval stays the sole input to decideApproval. */
export type TaskScope = { goal: string; doneWhen: string[]; hosts: string[]; refs: string[]; scoped: boolean };
export function taskScope(approval: Pick<PendingApprovalView, 'tool' | 'args'>): TaskScope | null {
  if (approval.tool !== 'create_task' && approval.tool !== 'revise_task') return null;
  const args = record(approval.args) ? approval.args : null;
  if (!args) return null;
  const scope = record(args.execution_scope) ? args.execution_scope : null;
  const goal = scope && text(scope.goal, 2000) ? scope.goal : text(args.objective, 2000) ? args.objective : null;
  if (goal === null) return null;
  return { goal, doneWhen: list(args.done_criteria, 12, 400) ? args.done_criteria : [],
    hosts: scope && list(scope.egress_hosts, 16, 260) ? scope.egress_hosts : [],
    refs: scope && list(scope.credential_refs, 16, 130) ? scope.credential_refs : [], scoped: scope !== null };
}

/** an email a built agent asks to send, read from the exact args the approval binds to (dispatch hashes them), so
 * the client sees the very recipient, subject and body that will go out. Anything not well formed shows the plain card. */
export type EmailScope = { to: string; subject: string; body: string };
export function emailScope(approval: Pick<PendingApprovalView, 'tool' | 'args'>): EmailScope | null {
  if (approval.tool !== 'send_email' || !record(approval.args)) return null;
  const { to, subject, body } = approval.args;
  return text(to, 254) && text(subject, 998) && text(body, 50_000) ? { to, subject, body } : null;
}

/** D6 / 04.88: a named query the designer switched on is approved with the build. The card shows each one in words: the
 * connection BY NAME, what it may return (the row cap, the client filter) and the exact SQL. Anything not well formed is left
 * out (the build still shows its profile and model, and the approval itself is unchanged). */
export type NamedQueryRow = { name: string; connection: string; rowCap: number; tenantColumn: string | null; sql: string;
  /** the parameter filled with the signed-in customer's id (never by the agent), or null. */
  visitor: string | null;
  /** no tenant filter, because the client marked the database as theirs alone. */
  open: boolean;
  /** free SQL: the tables and columns the agent's own SELECTs may read (no fixed SQL), or null for a fixed query. */
  tables: { table: string; columns: string[] }[] | null;
  /** the self-test reads the database too: with free SQL by the approved declaration's own marker, with a fixed question when it names no
   * person (`kept_query_reads.names_no_person`: anyone may ask it, or it is a team agent's own). */
  selfTest: boolean };

/** a free-SQL access's approved list, exactly as declared; anything not well formed drops the whole row. */
function freeTables(value: unknown): { table: string; columns: string[] }[] | null {
  if (!record(value)) return null;
  const entries = Object.entries(value);
  if (entries.length === 0 || entries.length > 30) return null;
  const rows = entries.map(([table, columns]) => text(table, 130) && list(columns, 60, 63) && columns.length > 0
    ? { table, columns } : null);
  return rows.every(row => row !== null) ? rows as { table: string; columns: string[] }[] : null;
}

export function namedQueries(description: Record<string, unknown>, team = false): NamedQueryRow[] {
  const found = Array.isArray(description.kept_queries) ? description.kept_queries : [];
  return found.flatMap((item): NamedQueryRow[] => {
    const declaration = record(item) ? item.declaration : undefined;
    const query = record(declaration) ? declaration.query : undefined;
    const binding = record(declaration) ? declaration.binding : undefined;
    if (!record(query) || !record(binding) || !text(query.name, 80) || !text(binding.credential, 130)
      || typeof query.row_cap !== 'number') return [];
    if (query.tables !== undefined) {
      const tables = freeTables(query.tables);
      return tables === null || query.sql !== undefined ? [] : [{ name: query.name, connection: binding.credential,
        rowCap: query.row_cap, sql: '', tenantColumn: null, visitor: null, open: query.tenant_scoped === false, tables,
        selfTest: query.self_test === true }];
    }
    if (!text(query.sql, 4000)) return [];
    return [{ name: query.name, connection: binding.credential, rowCap: query.row_cap, sql: query.sql,
      tenantColumn: query.tenant_scoped === true && text(query.tenant_column, 80) ? query.tenant_column : null,
      visitor: text(query.visitor, 80) ? query.visitor : null, open: query.tenant_scoped === false, tables: null,
      selfTest: query.public === true || (team && !query.visitor && !query.lookup) }];
  });
}

export function approvalPresentation(approval: Pick<PendingApprovalView, 'tool' | 'description'> & Partial<Pick<PendingApprovalView, 'args'>>) {
  const scope = approval.args === undefined ? null : databaseScope({ tool: approval.tool, args: approval.args });
  if (scope) return { label: 'Let a task use your database', decisionLabel: 'this task\u2019s access', build: false as const, scope };
  if (approval.tool !== 'brain.build_agent') {
    // an email's description is the whole message; its decision line names the email, not the body
    const label = approval.args !== undefined && emailScope({ tool: approval.tool, args: approval.args })
      ? 'this email' : approval.description || 'this action';
    const task = approval.args === undefined ? null : taskScope({ tool: approval.tool, args: approval.args });
    return { label, decisionLabel: label, build: false as const, ...(task ? { task } : {}) };
  }
  const base = { label: 'Build your agent', decisionLabel: 'building your agent', build: true as const };
  try {
    const description: unknown = JSON.parse(approval.description);
    if (!record(description)) return base;
    // the one build card. Every field is read on its own, from the one table in buildCardFields.ts, and a field the
    // host did not send is simply not drawn. A choice the approval's own metadata contradicts is not drawn either.
    const card = readBuildCard(description);
    const metadata = record(description.metadata) ? description.metadata : {};
    if (card.profile && typeof metadata.profile === 'string' && metadata.profile !== card.profile.value) card.profile = null;
    if (card.audience && typeof metadata.audience === 'string' && metadata.audience !== card.audience.value) card.audience = null;
    const { model } = metadata;
    // A presentation bound, not truncation: unsupported identifiers are marked
    // unavailable in full, so a hidden suffix cannot change the apparent model.
    const modelLabel = typeof model === 'string' && model.length <= 160
      && /^[a-zA-Z0-9][a-zA-Z0-9._-]*:[a-zA-Z0-9][a-zA-Z0-9._/-]*$/.test(model) ? model : undefined;
    return { ...base, card, model: modelLabel, queries: namedQueries(description, card.audience?.value === 'internal') };
  } catch {
    return base;
  }
}
