/** 05.37 / the owner's spec review, risk acceptance and Deliver click. Every fact comes from the host's engine
 * records; a late answer for another user or workspace is discarded, never shown. The request identity belongs to
 * one displayed spec: it is kept until a result returns, so a lost response or reload retries the SAME click. */
import type { Ungraded } from '../components/testWords';
import { ApiFixError, getApiAuthRevision, requestJson } from './client';
import { notifyBlueprintChanged } from './blueprintClient';

// The wire shapes are generated from the host's models (scripts/gen_wire_types.py); only the checks below are written here.
export type { ReviewCard, GateSummary as ReviewGates, EvidenceRow, DraftOffer, PhaseView, SourceView } from './generated';
import type { AutopilotView, FinalTestView, ReviewCard } from './generated';
import { namedDocuments, type ReplacedDocument } from './goLiveClient';
import { newAttempt } from '../store/liveAttempt';

/** Go live after build (owner, 2026-11-27): the current build's latest final test, as information beside Go live, never a
 * condition; `FinalTestView` with every field settled. */
/** `failed`: the report's answers that failed (null from an older host); the rest of `of` that neither passed nor failed was not graded. */
export type ReviewTest = { readonly state: NonNullable<FinalTestView['state']>; readonly passed: number | null; readonly of: number | null;
  readonly failed?: number | null;
  /** of the rest, the ones the test could not run */
  readonly untested?: number | null; readonly ungraded?: Ungraded | null;
  /** the test ended before it had asked or judged every question (a limit, a refusal, a cancel) */
  readonly stopped?: boolean;
  /** true while the platform is about to start this build's promised self-test by itself; said only with `none` */
  readonly due?: boolean };
const UNGRADED: ReadonlyArray<string> = ['could_not_run', 'stopped', 'no_verdict'];

const retained = new Map<string, string>();
const storageKey = (kind: string, workspaceId: string, hash: string) => `agentogami:designer:${kind}:${workspaceId}:${hash}`;
function identity(kind: string, workspaceId: string, hash: string): string {
  const key = storageKey(kind, workspaceId, hash);
  let value = retained.get(key);
  if (!value) { try { value = sessionStorage.getItem(key) ?? undefined; } catch { /* Storage is optional. */ } }
  if (!value || value.length > 200) value = `${kind}-${crypto.randomUUID()}`;
  retained.set(key, value);
  try { sessionStorage.setItem(key, value); } catch { /* Storage is optional. */ }
  return value;
}
function release(kind: string, workspaceId: string, hash: string): void {
  const key = storageKey(kind, workspaceId, hash);
  retained.delete(key);
  try { sessionStorage.removeItem(key); } catch { /* Storage is optional. */ }
}

const isObject = (value: unknown): value is Record<string, unknown> => value !== null && typeof value === 'object' && !Array.isArray(value);
const strings = (value: unknown): value is string[] => Array.isArray(value) && value.every(item => typeof item === 'string');
export function validReview(value: unknown, workspaceId: string): value is ReviewCard {
  if (!isObject(value) || value.workspace_id !== workspaceId) return false;
  const approval = value.approval, deliver = value.deliver, spec = value.spec, gates = value.gates, draft = value.draft;
  const phases = value.phases, sources = value.sources;
  return Array.isArray(phases) && phases.every(row => isObject(row) && typeof row.phase === 'string' && typeof row.label === 'string'
      && strings(row.reasons) && ['passed', 'open', 'blocked', 'out_of_date', 'failed'].includes(row.status as string))
    && (value.current_phase === null || typeof value.current_phase === 'string')
    && Array.isArray(sources) && sources.every(row => isObject(row) && typeof row.key === 'string'
      && (row.kind === 'knowledge' || row.kind === 'connection') && ['resolved', 'waived', 'pending', 'withdrawn'].includes(row.state as string))
    && isObject(approval) && typeof approval.approved === 'boolean' && typeof approval.rejected === 'boolean'
    && isObject(deliver) && typeof deliver.clicked === 'boolean' && typeof deliver.available === 'boolean' && strings(deliver.reasons)
    && typeof value.can_approve === 'boolean' && strings(value.can_accept_risk) && strings(value.blockers)
    && (spec === null || (isObject(spec) && typeof spec.spec_hash === 'string' && typeof spec.name === 'string' && typeof spec.version === 'string'))
    && (gates === null || (isObject(gates) && typeof gates.evaluation_id === 'string' && isObject(gates.gates)
      && typeof gates.eligible === 'boolean' && strings(gates.failing) && strings(gates.accepted_exceptions)
      && typeof gates.passed === 'number' && typeof gates.of === 'number'))
    && Array.isArray(value.evidence) && value.evidence.every(row => isObject(row) && typeof row.setting === 'string'
      && typeof row.value === 'string' && typeof row.evidence === 'string'
      && (row.kind === 'client_words' || row.kind === 'page' || row.kind === 'test'))
    && (draft === null || (isObject(draft) && draft.ready === true && typeof draft.purpose === 'string' && strings(draft.report)
      && strings(draft.untested) && strings(draft.sources)))
    // The running self-test's count (journal facts): whole numbers, at least one case, never more done than scheduled.
    && (value.self_test === undefined || value.self_test === null || (isObject(value.self_test)
      && Number.isSafeInteger(value.self_test.done) && Number.isSafeInteger(value.self_test.total)
      && (value.self_test.total as number) > 0 && (value.self_test.done as number) >= 0 && (value.self_test.done as number) <= (value.self_test.total as number)));
}

const count = (value: unknown) => Number.isSafeInteger(value) && (value as number) >= 0 ? value as number : null;
/** The card's test state as the panel shows it. A card without one (an older host) or with a malformed one reads as `none`; counts that
 * are not whole numbers, or more passed than ran, are left out rather than shown. */
export function testOf(card: ReviewCard): ReviewTest {
  const test: unknown = card.test;
  if (!isObject(test) || !['none', 'running', 'passed', 'issues', 'not_run'].includes(test.state as string)) return { state: 'none', passed: null, of: null };
  if (test.state === 'none') return { state: 'none', passed: null, of: null, due: test.due === true };
  const passed = count(test.passed), of = count(test.of);
  // why a finished test graded nothing (testWords.ts); a reason Studio does not know is read as none
  const ungraded = UNGRADED.includes(test.ungraded as string) ? test.ungraded as Ungraded : null;
  // no case ran (or none can): never a pass count, only how many questions could not run, when known
  if (test.state === 'not_run') return { state: 'not_run', passed: null, of: of !== null && of > 0 ? of : null, ungraded };
  const both = passed !== null && of !== null && of > 0 && passed <= of;
  const failed = count(test.failed), untested = count(test.untested);
  return { state: test.state as ReviewTest['state'], passed: both ? passed : null, of: both ? of : null,
    failed: both && failed !== null && failed <= of - passed ? failed : null,
    untested: both && untested !== null && untested <= of - passed - (failed ?? 0) ? untested : null, ungraded: both ? ungraded : null,
    stopped: typeof test.stop_reason === 'string' };
}

const base = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}/designer`;
async function checked(workspaceId: string, revision: number, call: Promise<unknown>): Promise<ReviewCard> {
  const result = await call;
  if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete review', 'AbortError');
  if (!validReview(result, workspaceId)) throw new Error('Review evidence unavailable');
  return result;
}

/** RF-21: the committed build's autopilot window (did the client's build approval bind one, is it open, the rounds used and why it
 * closed), derived by the host like the designer's status line. Read-only; anything malformed is "no window", never a guess. */
export async function readAutopilot(workspaceId: string, signal: AbortSignal): Promise<AutopilotView> {
  const value = await requestJson<unknown>(`${base(workspaceId)}/autopilot`, { signal, cache: 'no-store' });
  const item = isObject(value) ? value : {};
  const whole = (field: unknown) => Number.isSafeInteger(field) && (field as number) >= 0 ? field as number : 0;
  const wake = item.wake === 'pending' || item.wake === 'woken' || item.wake === 'given_up' || item.wake === 'report' ? item.wake : null;
  return { bound: item.bound === true, open: item.bound === true && item.open === true, used: whole(item.used),
    allowed: whole(item.allowed), reason: typeof item.reason === 'string' ? item.reason : null, wake };
}

export async function readReview(workspaceId: string, signal: AbortSignal): Promise<ReviewCard> {
  const revision = getApiAuthRevision();
  const result = await checked(workspaceId, revision, requestJson<unknown>(`${base(workspaceId)}/review`, { signal, cache: 'no-store' }));
  if (signal.aborted) throw new DOMException('Obsolete review', 'AbortError');
  return result;
}

async function act(kind: string, path: string, workspaceId: string, hash: string, body: Record<string, unknown>): Promise<ReviewCard> {
  const revision = getApiAuthRevision();
  const request_id = identity(kind, workspaceId, hash);
  try {
    const result = await checked(workspaceId, revision, requestJson<unknown>(`${base(workspaceId)}${path}`,
      { method: 'POST', body: JSON.stringify({ spec_hash: hash, request_id, ...body }), cache: 'no-store' }));
    release(kind, workspaceId, hash);
    return result;
  } catch (reason) {
    // The host refused this meaning (changed spec or reused identity): start fresh next time.
    if (reason instanceof ApiFixError && [403, 404, 409, 422].includes(reason.status)) release(kind, workspaceId, hash);
    throw reason;
  } finally { notifyBlueprintChanged(); }
}

export const decideSpec = (workspaceId: string, hash: string, decision: 'confirm' | 'reject') =>
  act(`approval-${decision}`, '/review/approval', workspaceId, hash, { decision });
export const acceptCarried = (workspaceId: string, hash: string, reportSha256: string) =>
  act(`carried-${reportSha256.slice(0, 16)}`, '/review/carried', workspaceId, hash, { report_sha256: reportSha256 });
/** Issue #111 /  phase 2: the recipient's click on a copy that carried no results; it binds this exact build and the cap they read, and is paid from their credits. */
export const clickCopySelfTest = (workspaceId: string, hash: string, cap: { cap_amount: number; cap_currency: string }) => act(`copy-self-test-${hash.slice(0, 16)}`, '/review/copy-self-test', workspaceId, hash, cap);
/** The Go live click. `publicLinkNotice`: the digest of the public link notice the card showed (`LiveView.public_link_notice`), sent
 * only when the card showed that sentence; with it the host also turns the public link on. `documents`: those with a new file, which it named too. */
export const clickDeliver = (workspaceId: string, hash: string, publicLinkNotice?: string | null, documents?: ReadonlyArray<ReplacedDocument>) =>
  newAttempt(workspaceId, () => act('deliver', '/deliver', workspaceId, hash, { ...(publicLinkNotice ? { public_link_notice: publicLinkNotice } : {}), ...namedDocuments(documents) }));

/** The client skips a source they named. The identity belongs to that source, so a retry is the same click. */
export async function skipSource(workspaceId: string, key: string): Promise<ReviewCard> {
  const revision = getApiAuthRevision();
  const request_id = identity('skip', workspaceId, key);
  try {
    const result = await checked(workspaceId, revision, requestJson<unknown>(`${base(workspaceId)}/sources/waive`,
      { method: 'POST', body: JSON.stringify({ key, request_id }), cache: 'no-store' }));
    release('skip', workspaceId, key);
    return result;
  } catch (reason) {
    if (reason instanceof ApiFixError && [403, 404, 409, 422].includes(reason.status)) release('skip', workspaceId, key);
    throw reason;
  } finally { notifyBlueprintChanged(); }
}

/** 05.26 / 05.52: the person gives the receipt `agentogami package --up` wrote. The host checks it (a passed, healthy build of this
 * agent) and records it for the delivered version; the Live step turns from the records, never from this answer. */
export async function recordReceipt(workspaceId: string, receipt: Record<string, unknown>): Promise<ReviewCard> {
  const revision = getApiAuthRevision();
  try {
    return await checked(workspaceId, revision, requestJson<unknown>(`${base(workspaceId)}/receipt`,
      { method: 'POST', body: JSON.stringify({ receipt }), cache: 'no-store' }));
  } finally { notifyBlueprintChanged(); }
}
