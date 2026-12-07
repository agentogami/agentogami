/** 05.25 / 04.99: the sample world and the improvement loop's person-owned controls. Every fact is the host's (wire types are
 * generated from its models); a late answer for another sign-in is discarded. Deciding a version names the candidate and the
 * decision, so a lost response or a second press is the same request. */
import { ApiFixError, getApiAuthRevision, requestJson } from './client';
import type { ImprovementHistory, ImprovementState, RoundStarted, SampleWorld, VersionReview, WeeklyAlert } from './generated';

export type { ImprovementHistory, ImprovementState, RoundStarted, SampleWorld, VersionReview, WeeklyAlert };

const ws = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}`;
async function fresh<T>(call: Promise<T>): Promise<T> {
  const revision = getApiAuthRevision();
  const result = await call;
  if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete answer', 'AbortError');
  return result;
}

// A host that answers with anything but the models it generated these types from has nothing to show: the card is hidden
// (the same as a host that does not serve the route), never half-drawn and never trusted.
const isObject = (value: unknown): value is Record<string, unknown> => value !== null && typeof value === 'object' && !Array.isArray(value);
const unavailable = () => new ApiFixError('unavailable', 404);
function validated<T>(value: unknown, ok: (value: Record<string, unknown>) => boolean): T {
  if (!isObject(value) || !ok(value)) throw unavailable();
  return value as T;
}
const decision = (value: unknown) => isObject(value) && typeof value.action === 'string' && typeof value.reason === 'string';

export const readSampleWorld = async (workspaceId: string, signal?: AbortSignal) =>
  validated<SampleWorld>(await fresh(requestJson<unknown>(`${ws(workspaceId)}/sample-world`, { signal, cache: 'no-store' })),
    value => typeof value.built === 'boolean' && Array.isArray(value.tables) && value.tables.every(table => isObject(table)
      && typeof table.name === 'string' && Array.isArray(table.columns) && Array.isArray(table.rows)));
export const readImprovement = async (workspaceId: string, signal?: AbortSignal) =>
  validated<ImprovementState>(await fresh(requestJson<unknown>(`${ws(workspaceId)}/improvement`, { signal, cache: 'no-store' })),
    value => decision(value.improve) && typeof value.weekly_scheduled === 'boolean'
      && (value.candidates === undefined || (Array.isArray(value.candidates) && value.candidates.every(item => isObject(item)
        && typeof item.task === 'string' && typeof item.candidate_id === 'string'))));
/** 05.60 / why each change to the built agent was made. Read-only and written by the platform; a host that does not
 * serve the route, or answers with another shape, shows nothing. */
export const readImprovementHistory = async (workspaceId: string, signal?: AbortSignal) =>
  validated<ImprovementHistory>(await fresh(requestJson<unknown>(`${ws(workspaceId)}/improvement/history`, { signal, cache: 'no-store' })),
    value => Array.isArray(value.versions) && value.versions.every(block => isObject(block) && Array.isArray(block.changes)
      && block.changes.every(change => isObject(change) && typeof change.why === 'string' && typeof change.what === 'string')));
export const readWeeklyAlerts = async (workspaceId: string, signal?: AbortSignal): Promise<ReadonlyArray<WeeklyAlert>> => {
  const value = await fresh(requestJson<unknown>(`${ws(workspaceId)}/improvement/alerts`, { signal, cache: 'no-store' }));
  if (!Array.isArray(value) || !value.every(item => isObject(item) && typeof item.evaluation_id === 'string'
    && Array.isArray(item.new_failures))) throw unavailable();
  return value as WeeklyAlert[];
};

const version = (workspaceId: string, task: string, candidateId: string) =>
  `${ws(workspaceId)}/improvement/${encodeURIComponent(task)}/versions/${encodeURIComponent(candidateId)}`;
const validReview = (value: Record<string, unknown>) => Array.isArray(value.changes) && typeof value.approvable === 'boolean'
  && typeof value.approved === 'boolean' && typeof value.rejected === 'boolean';
export const readVersion = async (workspaceId: string, task: string, candidateId: string, baseline: string, signal?: AbortSignal) =>
  validated<VersionReview>(await fresh(requestJson<unknown>(`${version(workspaceId, task, candidateId)}?baseline=${encodeURIComponent(baseline)}`,
    { signal, cache: 'no-store' })), validReview);
export const startRound = (workspaceId: string, task: string, candidateId: string, baseline: string) =>
  fresh(requestJson<RoundStarted>(`${version(workspaceId, task, candidateId)}/round`,
    { method: 'POST', body: JSON.stringify({ baseline }), cache: 'no-store' }));
export const decideVersion = async (workspaceId: string, task: string, candidateId: string, baseline: string,
    choice: 'confirm' | 'reject') =>
  validated<VersionReview>(await fresh(requestJson<unknown>(version(workspaceId, task, candidateId),
    { method: 'POST', body: JSON.stringify({ decision: choice, baseline, request_id: `version-${choice}-${candidateId.slice(0, 40)}` }), cache: 'no-store' })), validReview);

/** the weekly check's switch. Off by default; on, the platform re-tests the committed build once a week, each run capped at
 * `cap` (at most the build card's self-test cap, which `card_cap` names). Only the signed-in owner's own press switches it. */
export type WeeklyCap = { readonly amount: number; readonly currency: string };
/** `offer` is what the button offers, one weekly run of the approved set (at most `card_cap`); null with a card: no set yet. */
export type WeeklySwitch = { readonly on: boolean; readonly cap: WeeklyCap | null; readonly card_cap?: WeeklyCap | null;
  readonly offer?: WeeklyCap | null;
  /** what one weekly run usually costs (an observed estimate, shown only); null when not known. */
  readonly usual?: WeeklyCap | null };
const validSwitch = (value: Record<string, unknown>) => typeof value.on === 'boolean';
export const readWeekly = async (workspaceId: string, signal?: AbortSignal) =>
  validated<WeeklySwitch>(await fresh(requestJson<unknown>(`${ws(workspaceId)}/quality/weekly`, { signal, cache: 'no-store' })), validSwitch);
/** Switching on sends the cap and currency the button showed: the host records exactly them, or refuses a figure that is no
 * longer allowed ( review 1), and the panel reads the switch again. */
export const switchWeekly = async (workspaceId: string, on: boolean, requestId: string, shown: WeeklyCap | null) =>
  validated<WeeklySwitch>(await fresh(requestJson<unknown>(`${ws(workspaceId)}/quality/weekly`,
    { method: 'PUT', body: JSON.stringify({ request_id: requestId, on,
      ...(on && shown ? { cap: shown.amount, currency: shown.currency } : {}) }), cache: 'no-store' })), validSwitch);
