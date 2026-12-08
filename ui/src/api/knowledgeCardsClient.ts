/** 05.38, 05.59: the page-choice card, the documents card and the ingest cards. The client's tick list is the approval for reading pages: the
 * selection is issued by the host for the exact run that will read it, and the designer receives only its id through a
 * platform tool, never from this page. Every answer is validated; a late one for another user is discarded. */
import { ApiFixError, getApiAuthRevision, requestJson } from './client';

// The wire shapes are generated from the host's models (scripts/gen_wire_types.py); only the checks below are written here.
export type { IngestJob, KnowledgeSource, KnowledgeState, PageChoice, SourceText, TextSection } from './generated';
import type { IngestJob, KnowledgeSource, KnowledgeState, PageChoice, SourceText } from './generated';

const object = (value: unknown): value is Record<string, unknown> => value !== null && typeof value === 'object' && !Array.isArray(value);
const base = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}/designer`;
const states = ['selected', 'running', 'complete', 'partial', 'failed', 'unresolved'];

const strings = (value: unknown): value is string[] => Array.isArray(value) && value.every(item => typeof item === 'string');
/** 05.59: the page-choice card's plan. Everything in it came from a website, so each field is checked by its type; a link is made
 * only from an http(s) address (`webAddress`), and no field is ever read as markup. */
function validChoice(value: unknown): value is PageChoice {
  return object(value) && typeof value.run_id === 'string' && typeof value.call_id === 'string' && typeof value.host === 'string'
    && typeof value.site === 'string' && typeof value.total === 'number' && typeof value.brain_pick === 'number'
    && (value.source === 'sitemap' || value.source === 'links') && typeof value.note === 'string' && typeof value.truncated === 'boolean'
    && object(value.per_page) && typeof value.per_page.tokens === 'number' && typeof value.per_page.amount === 'number'
    && typeof value.per_page.currency === 'string'
    && Array.isArray(value.sections) && value.sections.every(section => object(section) && typeof section.route === 'string'
      && typeof section.total === 'number' && Array.isArray(section.pages) && section.pages.every(page => object(page)
        && typeof page.url === 'string' && typeof page.title === 'string' && typeof page.path === 'string' && strings(page.noise)
        && typeof page.suggested === 'boolean'))
    && (value.selection === null || (object(value.selection) && typeof value.selection.job_id === 'string'
      && typeof value.selection.run_id === 'string' && strings(value.selection.urls) && typeof value.selection.state === 'string'))
    // the brain's pick the ticks come from (absent from a host before it, and null while the ticks are the plan's own)
    && (value.pick === undefined || value.pick === null || (object(value.pick) && typeof value.pick.run_id === 'string'
      && typeof value.pick.call_id === 'string'));
}
function validJob(job: unknown): job is IngestJob {
  return object(job) && typeof job.job_id === 'string' && typeof job.run_id === 'string' && states.includes(job.state as string)
    && typeof job.pages_read === 'number' && Array.isArray(job.pages_skipped) && typeof job.chunks === 'number' && object(job.cost);
}

/** Issue #80, a source's AI summary is model-written text, so it is checked by its type here and shown only as plain text, never as markup. */
function validSummary(value: unknown): boolean {
  return value === undefined || value === null || (object(value) && ['done', 'writing', 'failed', 'unfinished'].includes(value.state as string)
    && (value.text === undefined || value.text === null || typeof value.text === 'string'));
}
function validSource(source: unknown): source is KnowledgeSource {
  return object(source) && typeof source.source_id === 'string' && typeof source.source === 'string' && (source.kind === 'page' || source.kind === 'document')
    && validSummary(source.summary) && (source.ready === undefined || typeof source.ready === 'boolean')
    && (source.ocr === undefined || source.ocr === null || ['waiting', 'off', 'failed'].includes(source.ocr as string))
    && (source.corrected_at === undefined || source.corrected_at === null || typeof source.corrected_at === 'string');
}
const validOffer = (value: unknown) => value === undefined || value === null || (object(value) && typeof value.available === 'boolean'
  && (value.credits === null || (typeof value.credits === 'number' && Number.isFinite(value.credits) && value.credits >= 0))
  && (value.charged === undefined || typeof value.charged === 'boolean'));

/** 05.59: the card for the brain's latest site map, or null when it has mapped none (the host answers null; a 404 means the same, from a host before this change). */
export async function readPageChoice(workspaceId: string, signal?: AbortSignal): Promise<PageChoice | null> {
  const revision = getApiAuthRevision();
  try {
    const result = await requestJson<unknown>(`${base(workspaceId)}/page-choice`, { signal, cache: 'no-store' });
    if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete page choice', 'AbortError');
    if (result === null) return null;
    if (!validChoice(result)) throw new Error('Page choice unavailable');
    return result;
  } catch (reason) {
    if (reason instanceof ApiFixError && reason.status === 404) return null;
    throw reason;
  }
}

/** The address of a page as a link target, only when it is a plain http(s) address (a sitemap is untrusted: `javascript:` and the
 * like are never a link). */
export function webAddress(url: string): string | null {
  try { const parsed = new URL(url); return parsed.protocol === 'https:' || parsed.protocol === 'http:' ? parsed.href : null; }
  catch { return null; }
}

export async function readKnowledge(workspaceId: string, signal?: AbortSignal): Promise<KnowledgeState> {
  const revision = getApiAuthRevision();
  const result = await requestJson<unknown>(`${base(workspaceId)}/knowledge`, { signal, cache: 'no-store' });
  if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete knowledge', 'AbortError');
  if (!object(result) || result.workspace_id !== workspaceId || typeof result.index !== 'string' || !Array.isArray(result.jobs)
    || !result.jobs.every(validJob) || typeof result.available !== 'boolean'
    || (result.sources !== undefined && !(Array.isArray(result.sources) && result.sources.every(validSource))) || !validOffer(result.summary_offer)) throw new Error('Knowledge unavailable');
  // P70: a host that does not list sources yet shows none (nothing to replace or remove), never an error.
  return { ...result, sources: result.sources ?? [] } as unknown as KnowledgeState;
}

const optionalNumber = (value: unknown) => value === undefined || value === null || (typeof value === 'number' && Number.isFinite(value));
/** one page of the text the agent reads of a source. Every field is document text or engine data: checked by its type, shown as plain text. */
export async function readSourceText(workspaceId: string, index: string, sourceId: string, offset = 0, limit = 20, signal?: AbortSignal): Promise<SourceText> {
  const revision = getApiAuthRevision();
  const query = new URLSearchParams({ index, offset: String(offset), limit: String(limit) });
  const result = await requestJson<unknown>(`${base(workspaceId)}/knowledge/sources/${encodeURIComponent(sourceId)}/text?${query}`, { signal, cache: 'no-store' });
  if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete text', 'AbortError');
  if (!object(result) || result.source_id !== sourceId || typeof result.source !== 'string' || typeof result.correctable !== 'boolean'
    || typeof result.total !== 'number' || typeof result.offset !== 'number' || typeof result.ready !== 'boolean'
    || (result.coverage_note !== undefined && result.coverage_note !== null && typeof result.coverage_note !== 'string')
    || (result.corrected_at !== undefined && result.corrected_at !== null && typeof result.corrected_at !== 'string')
    || !Array.isArray(result.sections) || !result.sections.every(section => object(section) && typeof section.heading === 'string'
      && typeof section.text === 'string' && optionalNumber(section.page_from) && optionalNumber(section.page_to) && optionalNumber(section.ocr_quality)))
    throw new Error('Text unavailable');
  return result as unknown as SourceText;
}

/** every section of a source, read in pages of 100: the document a correction replaces it with. */
export async function readWholeText(workspaceId: string, index: string, sourceId: string): Promise<string[]> {
  const texts: string[] = [];
  for (let offset = 0; ; offset += 100) {
    const page = await readSourceText(workspaceId, index, sourceId, offset, 100);
    texts.push(...page.sections.map(section => section.text));
    if (page.sections.length === 0 || texts.length >= page.total) return texts;
  }
}

/** The tick list for the run that will read it. The host issues one selection per call and refuses another person's run. */
export async function selectPages(index: string, runId: string, urls: ReadonlyArray<string>): Promise<string> {
  const revision = getApiAuthRevision();
  const result = await requestJson<{ job_id?: unknown }>('/api/knowledge/selections/pages',
    { method: 'POST', body: JSON.stringify({ index, run_id: runId, urls }), cache: 'no-store' });
  if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete selection', 'AbortError');
  if (typeof result.job_id !== 'string' || !/^[a-f0-9]{32}$/.test(result.job_id)) throw new Error('Selection was not recorded');
  return result.job_id;
}

/** The same approval for an uploaded document: the client's upload is the tick list. P69: `internalColumns` are the CSV
 * columns the client marks internal (a catalog's cost price, a supplier); the host cuts them out before the file is read in.
 * P70: `replaces` is the name or id of one of the client's own sources that this upload takes the place of (a weekly refresh).
 * `correction` says the upload is the text the person typed to correct `replaces`. */
export async function selectDocument(index: string, runId: string, artifactRef: string,
  internalColumns: ReadonlyArray<string> = [], replaces?: string, correction = false): Promise<string> {
  const revision = getApiAuthRevision();
  const result = await requestJson<{ job_id?: unknown }>('/api/knowledge/selections/documents',
    { method: 'POST', body: JSON.stringify({ index, run_id: runId, artifact_id: artifactRef,
      ...(internalColumns.length > 0 ? { internal_columns: internalColumns } : {}),
      ...(replaces ? { replaces } : {}), ...(correction ? { correction: true } : {}) }), cache: 'no-store' });
  if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete selection', 'AbortError');
  if (typeof result.job_id !== 'string' || !/^[a-f0-9]{32}$/.test(result.job_id)) throw new Error('Selection was not recorded');
  return result.job_id;
}

/** P70: the client's approval to delete one of its own sources (by name or id) and all its chunks; the designer's
 * `remove_source` deletes exactly that source. An unknown or another workspace's source is refused (403). */
export async function selectRemoval(index: string, runId: string, source: string): Promise<string> {
  const revision = getApiAuthRevision();
  const result = await requestJson<{ job_id?: unknown }>('/api/knowledge/selections/removals',
    { method: 'POST', body: JSON.stringify({ index, run_id: runId, source }), cache: 'no-store' });
  if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete selection', 'AbortError');
  if (typeof result.job_id !== 'string' || !/^[a-f0-9]{32}$/.test(result.job_id)) throw new Error('Selection was not recorded');
  return result.job_id;
}

export function selectionRefused(reason: unknown): boolean {
  return reason instanceof ApiFixError && [403, 404, 409, 422].includes(reason.status);
}
