import type { MessageKey } from '../i18n';

/** P70, what a skipped source's reason means in plain words. The engine records a fixed code per skipped page or file (its
 * own for what it saw, and the name of an error class for the rest and for jobs recorded before ); Simple view never shows the code, only this sentence, in the
 * person's language. A code this page does not know yet reads as the general sentence. */
const keys: Readonly<Record<string, MessageKey>> = {
  'unchanged': 'knowledge.skip.unchanged',
  // the engine's fixed codes for what it saw
  'robots': 'knowledge.skip.robots',
  'blocked': 'knowledge.skip.blocked',
  'not-found': 'knowledge.skip.notFound',
  'unavailable': 'knowledge.skip.unavailable',
  'redirected': 'knowledge.skip.redirected',
  'binary': 'knowledge.skip.binary',
  'blank': 'knowledge.skip.blank',
  'scanned-no-text': 'knowledge.skip.scanned',
  'unsupported-format': 'knowledge.skip.unsupported',
  'too-long-for-embedding-window': 'knowledge.skip.tooLong',
  'embedding-count-mismatch': 'knowledge.skip.unfinished',
  'renderer-unavailable': 'knowledge.skip.renderer',
  'RendererUnavailable': 'knowledge.skip.renderer',
  'render-limit': 'knowledge.skip.renderLimit',   // the reading's cap of pages sent to the browser service
  'internal-column-not-found': 'knowledge.skip.columnMissing',
  'internal-columns-need-csv': 'knowledge.skip.needCsv',
  'internal-columns-misaligned': 'knowledge.skip.misaligned',
  'WebRequestRefused': 'knowledge.skip.page',
  'AttachmentConversionError': 'knowledge.skip.file',
  'GuardViolation': 'knowledge.skip.stopped',
  'GovernanceBypass': 'knowledge.skip.stopped',
  'NotFound': 'knowledge.skip.stopped',
  'StateUnavailable': 'knowledge.skip.stopped',
  'StaleGeneration': 'knowledge.skip.stopped',
  'KernelStop': 'knowledge.skip.stopped',
  'LimitReached': 'knowledge.skip.stopped',
};

export type SkippedSource = Readonly<Record<string, unknown>>;

export function skipReasonKey(reason: unknown): MessageKey {
  return typeof reason === 'string' && Object.hasOwn(keys, reason) ? keys[reason] : 'knowledge.skip.other';
}

/** The names the client typed that a CSV did not have (their own words, sent back by the host with the code). */
export function skipColumns(item: SkippedSource): string {
  return Array.isArray(item.columns) ? item.columns.filter((name): name is string => typeof name === 'string').join(', ') : '';
}
