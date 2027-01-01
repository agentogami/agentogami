import { hasMessage, type MessageKey } from '../i18n';

type Say = (key: MessageKey, vars?: Record<string, string | number>) => string;

/** The status line of a turn in the person's language (the English text is `runOutcome`'s table, unchanged: a status or a
 * stop reason this build has no word for keeps the English the table gave). */
export function statusWords(t: Say, status: string, reason: string | null, english: string): string {
  if (status === 'limit_reached' && reason) {
    const limit = `run.limit.${reason}`;
    return t('run.status.stoppedFor', { reason: hasMessage(limit) ? t(limit) : reason });
  }
  const key = `run.status.${status}`;
  return hasMessage(key) ? t(key) : english;
}

// The class names a failed run's `run.failed` event carries (kernel/runtime/lifecycle.py `_fail`: `type(error).__name__`), sorted
// by exact name, never by a part of it (CLAUDE.md rule 8). Owner bug 2026-11-02: the earlier pattern matched "model" in
// `UnexpectedModelBehavior` and blamed the AI service for a turn the brain itself got stuck in.
// The AI service did not answer: the gateway's typed provider errors (kernel/gateway/errors.py `GatewayError`, `Transient`,
// `Fatal`), PydanticAI's provider wrappers (`ModelAPIError`, `ModelHTTPError`), httpx's transport errors, the transport names
// the gateway's classifier counts (errors.py `_TRANSPORT_ERROR_TYPES`, from Hermes agent/error_classifier.py) and the provider
// SDKs' busy or down statuses. tests/test_run_failure_words.py keeps this list a superset of the host's.
export const SERVICE_FAILURES: ReadonlySet<string> = new Set([
  'GatewayError', 'Transient', 'Fatal', 'ModelAPIError', 'ModelHTTPError',
  'TransportError', 'TimeoutException', 'ConnectTimeout', 'ReadTimeout', 'WriteTimeout', 'PoolTimeout', 'NetworkError',
  'ConnectError', 'ReadError', 'WriteError', 'CloseError', 'ProtocolError', 'RemoteProtocolError', 'ProxyError',
  'ConnectionError', 'ConnectionResetError', 'ConnectionAbortedError', 'BrokenPipeError', 'TimeoutError',
  'ServerDisconnectedError', 'SSLError', 'SSLZeroReturnError', 'SSLWantReadError', 'SSLWantWriteError', 'SSLEOFError',
  'SSLSyscallError', 'APIConnectionError', 'APITimeoutError', 'RateLimitError', 'InternalServerError', 'OverloadedError',
  // the openai client's in-band error, an error chunk inside a stream that answered 200 (gateway/errors.py `classify`, H1-01)
  'APIError',
]);
// The model answered but the turn got stuck on its side (hosts/quality_evidence.py `AGENT_CAUSED`): the SDK's
// `UnexpectedModelBehavior` (a tool's or the output's retries spent, an empty answer), a tool call cut at the output limit, or
// a call left unanswered. Trying again or saying it differently helps; waiting for the service does not.
export const STUCK_FAILURES: ReadonlySet<string> = new Set(['UnexpectedModelBehavior', 'IncompleteToolCall', 'pending_calls']);

// The AI service's key for this agent could not be resolved (gateway/model.py resolves it before each attempt and raises
// contracts.py `SecretUnavailable`, never retried): usually a set-up problem, but its `internal` kind can be a passing
// database fault, so the next step is to try again and, if it keeps failing, ask whoever runs this Studio.
export const SETUP_FAILURES: ReadonlySet<string> = new Set(['SecretUnavailable']);

// the fixed reason code a `run.failed` event (`reason`) or a failed run's result (`failure_reason`) may carry, matched
// exactly. `provider_auth`: the AI provider refused the workspace's account or key (HTTP 401 or 403); retrying never helps.
export const PROVIDER_AUTH = 'provider_auth';
// `byok_key_unavailable`: the agent runs on the workspace's own provider key, which is missing or no longer opens (nothing was sent);
// `model_settings_refused`: the agent's saved model settings cannot run on this deployment. Both are fixed in Models & Providers
// (`MODELS_SETTINGS_PATH`); a refused run start (HTTP 409, `detail.code`) carries the same codes.
export const BYOK_KEY_UNAVAILABLE = 'byok_key_unavailable';
export const MODEL_SETTINGS_REFUSED = 'model_settings_refused';
export const MODELS_SETTINGS_PATH = '/settings/models';
// `turn_stuck`: a host's code for a turn stuck on the agent's side (kernel/events/registry.py `TURN_STUCK`, from a STUCK class name),
// so a page opened after the run ended says what the live event said.
export const TURN_STUCK = 'turn_stuck';

export type FailureKind = 'unknown' | 'service' | 'setup' | 'stuck' | 'account' | 'ownKey' | 'modelSettings' | 'other';

/** The reason codes whose fix is in Models & Providers: the notice links there. */
export function fixedInModels(reason?: string | null): boolean {
  return reason === BYOK_KEY_UNAVAILABLE || reason === MODEL_SETTINGS_REFUSED;
}

export function failureKind(failure: string | null, reason?: string | null): FailureKind {
  if (reason === PROVIDER_AUTH) return 'account';
  if (reason === BYOK_KEY_UNAVAILABLE) return 'ownKey';
  if (reason === MODEL_SETTINGS_REFUSED) return 'modelSettings';
  if (reason === TURN_STUCK) return 'stuck';
  if (failure === null) return 'unknown';
  return SERVICE_FAILURES.has(failure) ? 'service' : SETUP_FAILURES.has(failure) ? 'setup'
    : STUCK_FAILURES.has(failure) ? 'stuck' : 'other';
}

/** M4: why a failed turn failed, in plain words. The host sends only a class name (never a message) and, for a few failures, a
 * fixed reason code: a refused account or key says the provider did not accept it, a missing own key or model settings this
 * deployment cannot run say so (fixed in Models & Providers), a model-service class
 * says the AI service did not answer, a missing service key says the service is not set up, a stuck class says the turn got
 * stuck and stopped, any other class says something
 * broke inside the agent, and no name at all (the page was opened after the run ended) says only that the turn could not
 * finish and the service may be down. */
export function failureCause(t: Say, failure: string | null, reason?: string | null): string {
  const kind = failureKind(failure, reason);
  return t(kind === 'account' ? 'run.failed.causeAccount' : kind === 'ownKey' ? 'run.failed.causeOwnKey'
    : kind === 'modelSettings' ? 'run.failed.causeModelSettings' : kind === 'unknown' ? 'run.failed.cause' : kind === 'service' ? 'run.failed.causeModel'
    : kind === 'setup' ? 'run.failed.causeSetup' : kind === 'stuck' ? 'run.failed.causeStuck' : 'run.failed.causeOther');
}

/** Where a self-hosted server's model key goes, for the person who can set it (`RunOutcomeNotice`): the `.env` variables of the keys
 * the server's chat models need (`server_keys` of `GET /api/providers`), and whether the person is the operator, who can also set it
 * in Studio (Operator, Models and keys). */
export type ServerKeyHelp = { variables: string[]; operator: boolean };

/** What to do next: a refused account or key needs the workspace's administrator (retrying does not help), or, on a self-hosted
 * server whose owner reads it (`server`), names the server's key variable in `.env` and the restart (and Studio's page for the
 * operator); a stuck turn is helped by trying again or saying it differently, a set-up problem by trying again and then whoever runs
 * this Studio, any other by trying again in a moment. */
export function failureNext(t: Say, failure: string | null, reason?: string | null, server?: ServerKeyHelp | null): string {
  const kind = failureKind(failure, reason);
  if (kind === 'account' && server && server.variables.length > 0) {
    return t(server.operator ? 'run.failed.nextAccountOperator' : 'run.failed.nextAccountSelf', { variables: server.variables.join(', ') });
  }
  return t(kind === 'account' ? 'run.failed.nextAccount' : kind === 'ownKey' ? 'run.failed.nextOwnKey'
    : kind === 'modelSettings' ? 'run.failed.nextModelSettings' : kind === 'stuck' ? 'run.failed.nextStuck'
    : kind === 'setup' ? 'run.failed.nextSetup' : 'run.failed.next');
}

// Owner bug 2026-11-04: the quality report's line for a case whose run failed is the host's English with the run's class name in
// brackets (hosts/quality_evidence.py `RUN_AGENT`, `RUN_INCOMPLETE`, `RUN_RETRY`, `TRANSPORT_INCOMPLETE`, `TRANSPORT_RETRY`; the
// host's brain status line reads them back by prefix, so they stay as they are). tests/test_run_failure_words.py keeps these
// templates equal to the host's. `{}` is where the class name stands.
// `agent` is the second agent-side failure (the first runs once more); `agentEarlier` is the line of reports made before .
export const QUALITY_RUN_LINES: Readonly<Record<'agent' | 'agentEarlier' | 'twice' | 'retry' | 'transportTwice' | 'transportRetry', string>> = {
  agent: "its run failed on the agent's side ({}), also when run again; the case is incomplete",
  agentEarlier: "its run failed on the agent's side ({}); the case is incomplete and is not run again",
  twice: 'its run failed twice ({}); the case is incomplete',
  retry: 'its run failed ({}); the case runs once more',
  transportTwice: 'its model request failed in transport twice ({}); the case is incomplete',
  transportRetry: 'its model request failed in transport ({}); the case runs once more',
};
const CLASS_NAME = /^[A-Za-z_]\w{0,63}$/;
// The host's own lines (hosts/quality_evidence.py ROOM_RETRY, JUDGE_ROOM_RETRY, ROOM_INCOMPLETE, JUDGE_ROOM_INCOMPLETE), matched whole
const ROOM_LINES = [
  "today's spending limit, which this case shares with the account's other runs, stopped it before it finished while its own allowance had room; the case runs once more when room frees",
  "today's spending limit, shared with the account's other runs, stopped the check of this answer before its verdict; the check runs once more when room frees",
  "today's spending limit, which this case shares with the account's other runs, stopped it again before it finished, so it was not graded; this is not a fault of the agent",
  "today's spending limit, shared with the account's other runs, stopped the check of this answer again before its verdict, so it was not graded; this is not a fault of the agent",
];

const UNPAID_LINE = 'the account could not pay for this run (out of credits), so the case did not run and was not graded; this is not a fault of the agent';

/** The quality case's run-failure line in plain words, or null for any other line (a judge's reason, a check's evidence). The
 * class is looked up by its exact name (`failureKind`): a class the agent got stuck on says its answer did not match the format
 * the test needs, an AI-service class says the service did not answer, a missing key says it is not set up, and any other name,
 * or bracketed text that is not a class name at all, says only that the run did not finish: it is never repeated. */
export function qualityRunReason(t: Say, line: string): string | null {
  // Production 2026-12-11: a case stopped by a spending limit read as one the check could not decide. The host's lines
  // (capabilities/quality/grading.py, hosts/quality_judge.py `_no_verdict`) say a limit stopped it; said here in plain words.
  if (line === 'run stopped before completing (limit_reached: budget)') return t('quality.runStopped.budget');
  if (/^run stopped before completing \(limit_reached(: [a-z_]+)?\)$/.test(line)) return t('quality.runStopped.limit');
  if (line === 'judge run ended limit_reached without a verdict') return t('quality.runStopped.judge');
  // Today's spending limit, shared with the account's other work, stopped the test (hosts/quality_evidence.py ROOM_LINES). A report
  // row shows a case's last try only, so either line there means the test was not graded
  if (ROOM_LINES.includes(line)) return t('quality.runStopped.dayRoom');
  // The account could not pay for the case's run (hosts/quality_evidence.py UNPAID_LINE)
  if (line === UNPAID_LINE) return t('quality.runStopped.unpaid');
  for (const [which, template] of Object.entries(QUALITY_RUN_LINES)) {
    const [head, tail] = template.split('{}');
    if (line.length < head.length + tail.length || !line.startsWith(head) || !line.endsWith(tail)) continue;
    const name = line.slice(head.length, line.length - tail.length);
    if (which === 'retry' || which === 'transportRetry') return t('quality.runFailed.retry');
    const kind = CLASS_NAME.test(name) ? failureKind(name) : 'other';
    return t(kind === 'stuck' && (which === 'agent' || which === 'agentEarlier') ? 'quality.runFailed.stuck' : kind === 'service' ? 'quality.runFailed.service'
      : kind === 'setup' ? 'quality.runFailed.setup' : 'quality.runFailed.other');
  }
  return null;
}
