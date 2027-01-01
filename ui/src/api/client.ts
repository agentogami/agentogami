import type { AttachmentCatalog, AttachmentLimits, BackgroundTasks, BuildSpecValidationReport, BuildAudienceChoice, BuildAudienceRecord, BuildAutopilotChoice, BuildAutopilotRecord, BuildProfileChoice, BuildProfileRecord, ConnectionVerdict, RunResult as KernelRunResult, ScaffoldedToolList, SessionMode, SessionModeBody, TaskControlled, TaskStateBody, VaultSecretList } from "./generated";

const AUTH_TOKEN_KEY = "agentogami_token";
let apiAuthRevision = 0;
const apiAuthRevisionListeners = new Set<() => void>();

/** Per-person memory kept in this tab's session storage under these prefixes (unreadDocs.ts; sentMemory.ts, the Try message being
 * sent; hooks/agentName.ts, an agent's name): a change of who is signed in forgets it, so nothing of one person's is shown or sent for the next. */
export const unreadDocsPrefix = "agentogami:unread-docs:";
export const sendingPrefix = "agentogami:sending:";
export const shownNamePrefix = "agentogami:agent-name:";
/** The names of the files waiting on Home (store/stagedHomeFiles.ts), forgotten with them. */
export const homeFilesKey = "agentogami:home-files";
function forgetPerPersonMemory(): void {
  try {
    for (const key of Object.keys(sessionStorage)) if (key.startsWith(unreadDocsPrefix) || key.startsWith(sendingPrefix) || key.startsWith(shownNamePrefix) || key === homeFilesKey) sessionStorage.removeItem(key);
  } catch { /* no storage: nothing is kept */ }
}

function publishApiAuthRevision(): void {
  apiAuthRevision += 1;
  forgetPerPersonMemory();
  for (const listener of apiAuthRevisionListeners) listener();
}

export function getApiAuthRevision(): number {
  return apiAuthRevision;
}

export function subscribeApiAuthRevision(listener: () => void): () => void {
  apiAuthRevisionListeners.add(listener);
  return () => apiAuthRevisionListeners.delete(listener);
}

if (typeof window !== "undefined") {
  window.addEventListener("storage", (event) => {
    if (event.storageArea && event.storageArea !== localStorage) return;
    if (event.key === AUTH_TOKEN_KEY || event.key === null) {
      publishApiAuthRevision();
    }
  });
}

/** the person's identity changed on the host with no new token (they joined or left a team): every screen reads again under a
 * fresh query cache, and the session is read again, exactly as after a sign-in. */
export function announceIdentityChanged(): void {
  publishApiAuthRevision();
}

export function getApiToken(): string {
  return localStorage.getItem(AUTH_TOKEN_KEY) ?? "";
}

export function setApiToken(token: string): void {
  const clean = token.trim();
  const previous = getApiToken();
  if (clean) localStorage.setItem(AUTH_TOKEN_KEY, clean);
  else localStorage.removeItem(AUTH_TOKEN_KEY);
  if (clean !== previous) publishApiAuthRevision();
}

export function clearApiToken(): void {
  setApiToken("");
}

// ---- Sign in with Google ------------------------------------------------------------------------------------------
// matches hosts/google_signin.py; regenerate generated.ts once the host model is merged
/** `team` says team invites are on; `role` is `member` for a person invited into another account to talk to its team agents
 * (Studio shows the member's shell), `builder` for a person invited to build with that account's agents (Studio's own shell
 * without the owner's controls), `owner` for everyone else signed in with Google; `team_owner_email` is the member's or the
 * builder's team owner. */
export type TeamRole = 'owner' | 'builder' | 'member';
/** `operator`: the signed-in person is this deployment's operator (the admin area is theirs); `null` when the host does not say
 * (an older host, or nobody signed in by Google). `token_operator`: the stored token sent with the read is an operator's (true) or
 * not (false); `null` when no token was sent, the host refused it, or the host does not say. */
export type AuthSession = { google: boolean; signed_in: boolean; email: string | null; name: string | null; team: boolean;
  role: TeamRole | null; team_owner_email: string | null; operator: boolean | null; token_operator: boolean | null };
/** `ended`: a Google session that was valid in this page stopped being valid (a 401 with no token). It tells "your sign-in expired" apart
 * from "you never signed in", which a screen words very differently. It clears when a session is valid again. `endedInTeam`: the session
 * that ended was a builder's or a member's of another account's team (the owner may have removed them). Both are kept in this tab's session
 * storage, so the next page this tab opens (a reload, a typed address) still says why, instead of greeting a first visitor. `token`: the
 * stored token the last read was sent with ('' for none), so `token_operator` is only ever read for the token it was asked about. */
export type AuthSessionState = { loaded: boolean; session: AuthSession; ended?: boolean; endedInTeam?: boolean; token?: string };

/** Fired (once per removal) when a stored token is dropped because a Google session is how the person is signed in. */
export const savedTokenDroppedEvent = "agentogami:saved-token-dropped";
const NO_SESSION: AuthSession = { google: false, signed_in: false, email: null, name: null, team: false, role: null, team_owner_email: null,
  operator: null, token_operator: null };
const SESSION_ENDED_KEY = "agentogami:session-ended";
function storedEnding(): Pick<AuthSessionState, "ended" | "endedInTeam"> {
  try {
    const kept = typeof sessionStorage === "undefined" ? null : sessionStorage.getItem(SESSION_ENDED_KEY);
    return kept === null ? {} : { ended: true, endedInTeam: kept === "team" };
  } catch { return {}; }   // no storage: the ending is known in this page only
}
let authSessionState: AuthSessionState = { loaded: false, session: NO_SESSION, ...storedEnding() };
let authSessionStarted = false;
let authSessionRead = 0;
const authSessionListeners = new Set<() => void>();

function setAuthSessionState(next: AuthSessionState): void {
  authSessionState = next;
  try {
    if (next.ended) sessionStorage.setItem(SESSION_ENDED_KEY, next.endedInTeam ? "team" : "session");
    else sessionStorage.removeItem(SESSION_ENDED_KEY);
  } catch { /* no storage: nothing is kept */ }
  for (const listener of authSessionListeners) listener();
}

export function getAuthSessionState(): AuthSessionState {
  return authSessionState;
}

export function subscribeAuthSession(listener: () => void): () => void {
  authSessionListeners.add(listener);
  return () => authSessionListeners.delete(listener);
}

function readAuthSession(body: unknown): AuthSession {
  if (!body || typeof body !== "object") return NO_SESSION;
  const row = body as Record<string, unknown>;
  const signedIn = row.signed_in === true;
  return {
    google: row.google === true,
    signed_in: signedIn,
    email: signedIn && typeof row.email === "string" ? row.email : null,
    name: signedIn && typeof row.name === "string" ? row.name : null,
    team: row.team === true,
    role: signedIn && (row.role === "owner" || row.role === "builder" || row.role === "member") ? row.role : null,
    team_owner_email: signedIn && (row.role === "member" || row.role === "builder") && typeof row.team_owner_email === "string"
      ? row.team_owner_email : null,
    operator: signedIn && typeof row.operator === "boolean" ? row.operator : null,
    token_operator: typeof row.token_operator === "boolean" ? row.token_operator : null,
  };
}

/** Asks the host who the cookie says you are. It never 401s; if the host does not have the route (an older host) or cannot be
 * reached, Studio behaves as it did before Google sign-in: no Google button, the token alone. The session itself is the cookie's
 * alone; a stored token is sent only so the host can say whether it is an operator's (`token_operator`): Studio then asks no
 * admin route for a token that is not, and its browser logs no refusal. */
export async function refreshAuthSession(): Promise<void> {
  const mine = ++authSessionRead;
  const token = getApiToken();
  let next: AuthSession | null = null;
  try {
    const response = await fetch("/api/auth/session", { credentials: "same-origin",
      headers: token ? { Accept: "application/json", Authorization: `Bearer ${token}` } : { Accept: "application/json" } });
    if (response.ok) next = readAuthSession(await response.json().catch(() => undefined));
  } catch { /* unreachable host: handled below */ }
  if (mine !== authSessionRead) return; // a newer read answers
  // A failed read after a good one keeps what was known (but says nothing about the token); a first failed read is "Google is off".
  setAuthSessionState({ loaded: true, token,
    session: next ?? { ...(authSessionState.loaded ? authSessionState.session : NO_SESSION), token_operator: null },
    ...(next?.signed_in ? { ended: false, endedInTeam: false } : { ended: authSessionState.ended, endedInTeam: authSessionState.endedInTeam }) });
  // One identity at a time: the host asks the bearer token first and never looks at the cookie when one is sent, so a token left over
  // in this browser (rotated, invalid, or another person's) would override the Google session on every call. The Google session wins:
  // the token is dropped (this also drops what the old token's queries held and re-asks with the cookie).
  if (next?.signed_in && getApiToken() !== "") {
    setApiToken("");
    window.dispatchEvent(new Event(savedTokenDroppedEvent)); // the shell says so once: a token saved on purpose is not removed silently
  }
}

/** Read the session once, when the first screen that needs it mounts; later reads follow token changes and sign-out. */
export function startAuthSession(): void {
  if (authSessionStarted) return;
  authSessionStarted = true;
  void refreshAuthSession();
}

/** The session ended under a screen (a host restart forgets sessions): show the signed-out state, not an error wall. */
function endAuthSession(): void {
  if (!authSessionState.session.signed_in) return;
  authSessionRead += 1; // an older read in flight must not bring the session back
  const role = authSessionState.session.role;
  setAuthSessionState({ loaded: true, session: { ...NO_SESSION, google: authSessionState.session.google }, ended: true,
    endedInTeam: role === "builder" || role === "member" });
}

/** Full-page navigation to the host's Google start. `returnTo` is a same-site path; `signin_error` is removed from it. */
export function googleSignInUrl(returnTo: string): string {
  return `/api/auth/google/start?return_to=${encodeURIComponent(returnTo)}`;
}

/** Whether the host accepts `token`: one read of an authenticated route with it alone (`GET /api/workspaces`, no cookie). False only
 * on a 401, the host's answer to a token it does not hold; any other answer, or none (a host still starting), is not a refusal. */
export async function tokenAccepted(token: string): Promise<boolean> {
  try {
    const response = await fetch("/api/workspaces", { credentials: "omit",
      headers: { Accept: "application/json", Authorization: `Bearer ${token.trim()}` } });
    return response.status !== 401;
  } catch { return true; }
}

/** Saves an access token as THE identity, once the host accepts it (`tokenAccepted`; first install 2026-12-21: a mistyped token was
 * "saved" and the page then said the sign-in had expired). A Google session is ended first (the host would otherwise ask the token
 * first, and the menu would name a person the calls do not act as). Answers `refused` for a token the host does not hold and
 * `failed` when the host refused to end the session; neither saves anything. */
export async function signInWithToken(token: string): Promise<"saved" | "refused" | "failed"> {
  if (!(await tokenAccepted(token))) return "refused";
  if (authSessionState.session.signed_in) {
    let ok = false;
    try { ok = (await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" })).ok; } catch { /* not ok */ }
    if (!ok) { await refreshAuthSession(); return "failed"; }
    authSessionRead += 1;
    setAuthSessionState({ loaded: true, session: { ...NO_SESSION, google: authSessionState.session.google } });
  }
  setApiToken(token);
  return "saved";
}

/** Sign out of everything this browser holds: the Google session (the host forgets it) and any stored token. Returns false when
 * the host refused to end the session, so the person is told instead of seeing a silent no-op. */
export async function signOut(): Promise<boolean> {
  if (authSessionState.session.signed_in) {
    let ok = false;
    try { ok = (await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" })).ok; } catch { /* not ok */ }
    if (!ok) { await refreshAuthSession(); return false; }
    authSessionRead += 1;
    setAuthSessionState({ loaded: true, session: { ...NO_SESSION, google: authSessionState.session.google } });
  }
  const hadToken = getApiToken() !== "";
  setApiToken("");
  // What the signed-in person's queries held must go too, even when no token changed.
  if (!hadToken) publishApiAuthRevision();
  return true;
}

if (typeof window !== "undefined") {
  // A token saved or removed (here or in another tab) changes who the host sees: read the session again.
  subscribeApiAuthRevision(() => { if (authSessionStarted) void refreshAuthSession(); });
}

/** What the auth seam adds to every call to the host: the bearer token when one is saved. Both `fetchWithAuth` and the upload's XMLHttpRequest take their
 * headers from here, so a later change to the seam (a session, another scheme) cannot skip uploads. */
function authHeaders(headers: Headers = new Headers()): Headers {
  const token = getApiToken();
  if (token && !headers.has("Authorization")) headers.set("Authorization", `Bearer ${token}`);
  return headers;
}

/** The ONE auth seam (UI-IMPLEMENTATION-BRIEF §5): local/container = none;
 * bearer-token local auth when AGENTOGAMI_TOKEN is set; the P3 SaaS gateway
 * drops a session in here without touching callers. */
async function fetchWithAuth(path: string, init?: RequestInit): Promise<Response> {
  const headers = authHeaders(new Headers(init?.headers));
  if (!(init?.body instanceof FormData) && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const token = getApiToken();
  const response = await fetch(path, { ...init, headers });
  observeStatus(response.status, token, () => response.clone());
  if (response.ok && init?.method && init.method !== "GET") for (const listener of writeListeners) listener();
  return response;
}

const writeListeners = new Set<() => void>();
/** Called after every write the host took, before the page that sent it goes on: what was read before it may be out of date. */
export function subscribeWrites(listener: () => void): () => void {
  writeListeners.add(listener);
  return () => { writeListeners.delete(listener); };
}

/** What every answer does besides being read: a 401 with no token ends the Google session shown; a 402 opens the out-of-credits dialog. */
function observeStatus(status: number, token: string, copy: () => Response): void {
  if (status === 401 && !token) endAuthSession();
  if (status === 402) { //  (B7): out of credits, plan needed, agent paused
    const body = copy();
    void import("./paymentNeeded").then(found => found.announcePaymentNeeded(body)).catch(() => undefined);
  }
}

export class ApiFixError extends Error {
  /** The server's error string contains the fix — render verbatim. */
  constructor(message: string, readonly status: number, readonly reason?: string, readonly code?: string, readonly retryAfterS?: number,
    /** The request field a refusal names (`detail.field`), so a form can show it next to that field. */
    readonly field?: string) {
    super(message);
  }
}

/** N5 (e2e lane B re-run): a page read that is cut off on the way (the request aborted, the connection reset: not an answer from the
 * host) is asked once more, a second later, before a page says it is unavailable. An answer from the host (any HTTP status) is
 * never asked again by this: it says what it says. Pass it as a query's `retry`. */
export const retryTransportOnce = (failureCount: number, error: Error): boolean => failureCount < 1 && !(error instanceof ApiFixError);

export type SessionBusyConflict = { kind: 'session_busy'; active_run_id: string; status?: string };
export class SessionBusyError extends ApiFixError {
  constructor(readonly conflict: SessionBusyConflict) {
    super('Your message is queued until the current run ends.', 409);
  }
}

/** The plain message and code of a refusal body in any of the three shapes (the platform's `detail` object, billingkit's flat
 * `error` + `message`, the gateway's `error` object), or `undefined` for each part the body does not carry. */
function refusalParts(status: number, body: unknown): { message?: string; code?: string; field?: string } {
  if (!body || typeof body !== 'object') return {};
  const row = body as Record<string, unknown>;
  const text = (value: unknown) => (typeof value === 'string' && value ? value : undefined);
  const object = (value: unknown) => (value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : undefined);
  const detail = object(row.detail), error = object(row.error);
  const flat = status === 402 && typeof row.error === 'string' && typeof row.message === 'string';   // billingkit's {"error": code, "message"}
  return { message: text(detail?.message) ?? text(error?.message) ?? (flat ? text(row.message) : undefined),
    code: text(detail?.code) ?? text(error?.code) ?? (flat ? text(row.error) : undefined), field: text(detail?.field) };
}

/** Words the shell gives a refusal code in the person's language (App.tsx `useRefusalWords`), so a refusal any screen shows says its
 * next step; `undefined` keeps the host's own sentence. This module imports nothing for it: the shell sets it once. */
type RefusalWords = (code: string) => string | undefined;
let refusalWords: RefusalWords | null = null;
export function setRefusalWords(words: RefusalWords | null): void { refusalWords = words; }

/** The seconds a `Retry-After` header names (whole seconds only; a date or anything else is no answer). */
function retryAfterOf(raw: string | null): number | undefined {
  return raw !== null && /^\d{1,4}$/.test(raw.trim()) ? Number(raw) : undefined;
}

/** An answer read as JSON (`body` undefined when it was empty or not JSON) becomes its value, or the error the person is told. */
function settle<T>(status: number, body: any, retryAfter: string | null): T {
  const ok = status >= 200 && status < 300;
  // HE fix plan F7: an empty error, or a reply that is not JSON, still says what failed.
  if (status === 409 && body?.kind === 'session_busy' && typeof body.active_run_id === 'string' && body.active_run_id.trim()) {
    throw new SessionBusyError({ kind: 'session_busy', active_run_id: body.active_run_id,
      ...(typeof body.status === 'string' ? { status: body.status } : {}) });
  }
  //  (B7): a refusal in one of the billing shapes (`{"detail": {"code", "message"}}`, billingkit's `{"error", "message"}` on 402, the
  // gateway's `{"error": {"code", "message"}}`) keeps its code and plain message.
  const refusal = refusalParts(status, body);
  const code = typeof body?.code === 'string' ? body.code : refusal.code;
  const worded = !ok && code && refusalWords ? refusalWords(code) : undefined;
  if (!ok) throw new ApiFixError(worded || refusal.message || (typeof body?.error === 'string' && body.error) || (typeof body?.detail === 'string' && body.detail) || `HTTP ${status}`, status,
    typeof body?.reason === 'string' ? body.reason : undefined, code, retryAfterOf(retryAfter), refusal.field);
  if (body === undefined) throw new ApiFixError(`HTTP ${status}: the reply was not JSON`, status);
  return body as T;
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetchWithAuth(path, init);
  const body = await r.json().catch(() => undefined);
  return settle<T>(r.status, body, r.headers.get('Retry-After'));
}

/** The one POST that reports how much of its body has gone up: `fetch` has no upload progress, so the upload route alone goes through
 * XMLHttpRequest. Same bearer, same side effects of a 401 or 402 and same errors as `req`; `signal` aborts it. `onProgress` gets 0 to 1. */
function sendWithProgress<T>(path: string, body: FormData, signal: AbortSignal, onProgress: (fraction: number) => void): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    if (signal.aborted) { reject(new DOMException('Aborted', 'AbortError')); return; }
    const request = new XMLHttpRequest();
    const token = getApiToken();
    const stop = () => request.abort();
    const done = () => signal.removeEventListener('abort', stop);
    request.open('POST', path);
    authHeaders().forEach((value, name) => request.setRequestHeader(name, value));
    request.upload.onprogress = event => { if (event.lengthComputable && event.total > 0) onProgress(Math.min(1, event.loaded / event.total)); };
    request.upload.onload = () => onProgress(1);
    request.onload = () => {
      done();
      observeStatus(request.status, token, () => new Response(request.responseText, { status: request.status }));
      let parsed: unknown;
      try { parsed = JSON.parse(request.responseText); } catch { parsed = undefined; }
      try { resolve(settle<T>(request.status, parsed, request.getResponseHeader('Retry-After'))); } catch (failure) { reject(failure); }
    };
    request.onerror = () => { done(); reject(new TypeError('Network error')); };
    request.onabort = () => { done(); reject(new DOMException('Aborted', 'AbortError')); };
    signal.addEventListener('abort', stop, { once: true });
    request.send(body);
  });
}

export { req as requestJson };
export { fetchWithAuth as requestWithAuth };

export type { AttachmentCatalog, AttachmentLimits } from "./generated";
/** NET-NEW (REFERENCE-PARAMETERS "Attachments"): the host answers 429 with Retry-After when its uploads in flight are taken (two at a time, one a
 * person). A request is asked again after that many seconds (at most 10 each, 3 when the header is missing) for at most 30 seconds in all; then the
 * host's own sentence is shown. */
/** NET-NEW (REFERENCE-PARAMETERS "Attachments"): one upload request (ONE FILE, at most 25 MiB) is given 300 s and is then aborted, so a stalled
 * connection never holds the serial chain. The host's own worst case for one file is 120 s waiting for a converter slot plus 120 s converting
 * (`attachment_conversion.py`), plus the transfer, so 300 s lets even that finish; in production Cloudflare cuts a request at 100 s first. */
export const UPLOAD_REQUEST_TIMEOUT_S = 300;
export const UPLOAD_TIMEOUT_SENTENCE = 'Upload did not finish in time. Check the connection and add this file again.';
export const UPLOAD_RETRY_MAX_S = 10, UPLOAD_RETRY_DEFAULT_S = 3, UPLOAD_RETRY_TOTAL_S = 30;

function pause(seconds: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) { reject(new DOMException('Aborted', 'AbortError')); return; }
    const timer = setTimeout(() => { signal.removeEventListener('abort', stop); resolve(); }, seconds * 1000);
    const stop = () => { clearTimeout(timer); reject(new DOMException('Aborted', 'AbortError')); };
    signal.addEventListener('abort', stop, { once: true });
  });
}

async function uploadOneFile(sessionId: string, files: [File], signal: AbortSignal, onProgress: (fraction: number) => void = () => undefined): Promise<AttachmentCatalog[]> {
  const send = async () => {
    const body = new FormData();
    for (const file of files) body.append('files', file);
    // One request never holds the serial chain for ever: after UPLOAD_REQUEST_TIMEOUT_S it is aborted and the failure is named.
    const request = new AbortController();
    let timedOut = false;
    const stop = () => request.abort();
    signal.addEventListener('abort', stop, { once: true });
    const timer = setTimeout(() => { timedOut = true; request.abort(); }, UPLOAD_REQUEST_TIMEOUT_S * 1000);
    try {
      onProgress(0);   // every try starts its bar again (a refused one is asked again below)
      return await sendWithProgress<unknown>(`/api/sessions/${encodeURIComponent(sessionId)}/attachments`, body, request.signal, onProgress);
    } catch (failure) {
      if (timedOut && !signal.aborted) throw new ApiFixError(UPLOAD_TIMEOUT_SENTENCE, 408);
      throw failure;
    } finally { clearTimeout(timer); signal.removeEventListener('abort', stop); }
  };
  let result: unknown;
  for (let waited = 0; ;) {
    try { result = await send(); break; } catch (failure) {
      if (!(failure instanceof ApiFixError) || failure.status !== 429) throw failure;
      const wait = Math.max(1, Math.min(failure.retryAfterS ?? UPLOAD_RETRY_DEFAULT_S, UPLOAD_RETRY_MAX_S));
      if (waited + wait > UPLOAD_RETRY_TOTAL_S) throw failure;
      waited += wait;
      await pause(wait, signal);
    }
  }
  if (!Array.isArray(result) || result.length !== files.length || result.some(item =>
    !item || typeof item !== 'object' || typeof item.artifact_ref !== 'string' || !/^[0-9a-f]{32}$/.test(item.artifact_ref) ||
    typeof item.name !== 'string' || !item.name.trim() || !Number.isSafeInteger(item.tokens) || item.tokens < 0)) {
    throw new Error('Upload was not confirmed. Add this file again.');
  }
  return result;
}

/** ONE FILE PER REQUEST, always (REFERENCE-PARAMETERS "Attachments"): the host converts a file inside the upload request, a long Persian PDF takes
 * 15 to 20 s on the dev server and more on production's smaller one, and Cloudflare cuts a request that has not been answered in 100 s. Files of one
 * selection therefore go up one after the other, never together. A later file failing leaves the earlier ones on the host (a retry dedupes). */
/** Uploads from this tab run one at a time, in the order they were asked: the host lets a person have one upload in flight, and the
 * composer, a paste and the Documents panel can all add at once. A cancelled or failed one never holds up the next. */
let uploadChain: Promise<unknown> = Promise.resolve();

export function uploadSessionAttachments(sessionId: string, files: File[], signal: AbortSignal): Promise<AttachmentCatalog[]> {
  const run = uploadChain.then(async () => {
    if (signal.aborted) throw new DOMException('Aborted', 'AbortError');
    const catalogs: AttachmentCatalog[] = [];
    for (const file of files) catalogs.push(...await uploadOneFile(sessionId, [file], signal));
    return catalogs;
  });
  uploadChain = run.catch(() => undefined);
  return run;
}

/** NET-NEW (REFERENCE-PARAMETERS "Attachments"): the most uploads one Studio tab runs at once, 2 (owner request 2026-11-04: eight documents took 52 s one by
 * one). `UPLOAD_PARALLEL` is how many it runs now: the host takes ONE upload at a time from one person (`MAX_UPLOADS_PER_PRINCIPAL`, `hosts/attachments.py`) and answers
 * the second with 429, which this tab would wait out (3 s, for at most 30 s) and then fail a file that was only waiting. So it stays 1 until the host's per-person
 * number is raised to 2; then this one line is 2. A caller may ask for fewer or more; never more than the ceiling.
 * # DECISION-NEEDED: raise MAX_UPLOADS_PER_PRINCIPAL to 2 (one person could then hold both of the process's two upload slots) and set UPLOAD_PARALLEL to 2? - see
 * docs/REFERENCE-PARAMETERS.md "Attachments". */
export const UPLOAD_PARALLEL_MAX = 2;
export const UPLOAD_PARALLEL = 1;

/** The same one-file-per-request upload for a whole selection as ONE place in the chain (another add never slips in between its files), reporting each
 * file as it finishes: a file that fails does not stop the others. Only a cancel (the signal) rejects. Files are taken in order by up to
 * `options.parallel` lanes (the ceiling `UPLOAD_PARALLEL_MAX`); `onProgress` reports each file's bytes sent (0 to 1) as they go up. */
export function uploadEachAttachment(sessionId: string, files: File[], signal: AbortSignal,
  onResult: (index: number, result: { catalog: AttachmentCatalog } | { error: unknown }) => void,
  options: { parallel?: number; onProgress?: (index: number, fraction: number) => void } = {}): Promise<void> {
  const run = uploadChain.then(async () => {
    const width = Math.max(1, Math.min(Math.floor(options.parallel ?? UPLOAD_PARALLEL) || 1, UPLOAD_PARALLEL_MAX, files.length));
    let next = 0;
    const lane = async () => {
      for (let index = next++; index < files.length; index = next++) {
        if (signal.aborted) throw new DOMException('Aborted', 'AbortError');
        try { const [catalog] = await uploadOneFile(sessionId, [files[index]], signal, fraction => options.onProgress?.(index, fraction)); onResult(index, { catalog }); }
        catch (error) { if (signal.aborted) throw error; onResult(index, { error }); }
      }
    };
    await Promise.all(Array.from({ length: width }, lane));
  });
  uploadChain = run.catch(() => undefined);
  return run;
}

/** The caller's own attachment limits (the server enforces them): 8 files for an admin or a paid account, else 4. */
export const attachmentLimits = (signal?: AbortSignal) => req<AttachmentLimits>('/api/attachments/limits', { signal });

const post = (body: unknown): RequestInit => ({
  method: "POST",
  body: JSON.stringify(body),
});

export const api = {
  sessionMode: (workspaceId: string, sessionId: string) =>
    req<SessionMode>(`/api/workspaces/${encodeURIComponent(workspaceId)}/sessions/${encodeURIComponent(sessionId)}/mode`),
  selectSessionMode: (workspaceId: string, sessionId: string, body: SessionModeBody) =>
    req<SessionMode>(`/api/workspaces/${encodeURIComponent(workspaceId)}/sessions/${encodeURIComponent(sessionId)}/mode`, {
      method: "PUT", body: JSON.stringify(body),
    }),
  /** the signed-in person's own tasks that hold live work or are paused. */
  backgroundTasks: (signal?: AbortSignal) => req<BackgroundTasks>('/api/tasks', { signal }),
  /** pause, resume (`active`) or stop one of those tasks. `expected_revision` is the one the list showed; a stale one is a 409. */
  controlTask: (taskId: string, body: TaskStateBody) =>
    req<TaskControlled>(`/api/tasks/${encodeURIComponent(taskId)}/state`, { method: 'PUT', body: JSON.stringify(body) }),
  workspaceComposition: (wsId: string) =>
    req<BuildSpecValidationReport>(`/api/workspaces/${encodeURIComponent(wsId)}/composition`),
  setWorkspaceBuildProfile: (wsId: string, choice: BuildProfileChoice) =>
    req<BuildProfileRecord>(`/api/workspaces/${encodeURIComponent(wsId)}/composition/profile`,
      { method: 'PUT', body: JSON.stringify(choice) }),
  setWorkspaceBuildAudience: (wsId: string, choice: BuildAudienceChoice) =>
    req<BuildAudienceRecord>(`/api/workspaces/${encodeURIComponent(wsId)}/composition/audience`,
      { method: 'PUT', body: JSON.stringify(choice) }),
  // RF-21: whether the next build card lets the designer fix its instructions and retest by itself (the person's choice only)
  setWorkspaceBuildAutopilot: (wsId: string, choice: BuildAutopilotChoice) =>
    req<BuildAutopilotRecord>(`/api/workspaces/${encodeURIComponent(wsId)}/composition/autopilot`,
      { method: 'PUT', body: JSON.stringify(choice) }),
  // vault + connections (VAULT-AND-CONNECTORS §6: the value crosses HTTP
  // exactly HERE, UI field → vault — never chat, never the brain)
  vaultSecrets: (wsId: string) =>
    req<VaultSecretList>(`/api/workspaces/${encodeURIComponent(wsId)}/vault`),
  vaultStore: (
    wsId: string,
    body: {
      name: string;
      value: string;
      kind: string;
      scopes?: string[];
      // G2-sbx-C2: the exact URL the connection test may probe — declared
      // by the person here, never chosen by the model
      destination?: string;
    },
  ) => req<{ ref: string }>(`/api/workspaces/${encodeURIComponent(wsId)}/vault/secrets`, post(body)),
  vaultRotate: (wsId: string, name: string, value: string) =>
    req<{ ref: string }>(
      `/api/workspaces/${encodeURIComponent(wsId)}/vault/secrets/${encodeURIComponent(name)}/rotate`,
      post({ value }),
    ),
  vaultRevoke: (wsId: string, name: string) =>
    req<{ revoked: boolean }>(
      `/api/workspaces/${encodeURIComponent(wsId)}/vault/secrets/${encodeURIComponent(name)}/revoke`,
      post({}),
    ),
  // probes only the destination declared with the secret; base_url, if sent,
  // must equal it (G2-sbx-C2)
  connectionTest: (wsId: string, body: { name: string; base_url?: string }) =>
    req<ConnectionVerdict>(
      `/api/workspaces/${encodeURIComponent(wsId)}/connections/test`,
      post(body),
    ),
  connectionIntrospect: (wsId: string, name: string) =>
    req<{ schemas: unknown[] }>(
      `/api/workspaces/${encodeURIComponent(wsId)}/connections/introspect`,
      post({ name }),
    ),

  // the review lane (SCAFFOLD-SAFETY §5/§6)
  tools: (wsId: string) =>
    req<ScaffoldedToolList>(`/api/workspaces/${encodeURIComponent(wsId)}/tools`),
  scaffoldTasks: (wsId: string, signal?: AbortSignal) =>
    req<{ tasks: { task_id: string; objective: string }[] }>(`/api/workspaces/${encodeURIComponent(wsId)}/tools/execution-tasks`, { signal }),
  sandboxTest: (wsId: string, name: string, body: { task: string; version: number; request_key: string }) =>
    req<{ run_id: string }>(
      `/api/workspaces/${encodeURIComponent(wsId)}/tools/${encodeURIComponent(name)}/sandbox-test`,
      post(body),
    ),
  scaffoldResult: (runId: string, signal?: AbortSignal) => req<KernelRunResult>(`/api/runs/${encodeURIComponent(runId)}`, { signal }),

  /** §6.2 (founder decision 2026-07-11): rollback RESTORES v{N} to live
   * service — verified, event-recorded, rebuilt, old agent retired. `to` is
   * an INTEGER; request_id makes retries replay-safe (a network retry must
   * never rebuild twice). */
  rollback: (wsId: string, to: number, requestId: string) =>
    req<{
      current: number;
      rolled_back_to: number;
      agent_id: string;
      superseded_agent_id?: string | null;
      event_id: string;
      // HE fix plan F12: what went back to v{to} and what stays as it is now.
      restored?: string[];
      not_restored?: string[];
      conversation?: "carried_over" | "left_behind" | "retained";
      file_snapshots?: string;
      /** the actions of the version returned to that run without asking the person first (its own approved choice). */
      at_once?: string[];
    }>(`/api/workspaces/${wsId}/spec/rollback`, post({ to, request_id: requestId })),
};

/** sha256 over the EXACT text reviewed — the subject_ref a confirmation
 * binds to (PLATFORM-CONTRACTS §4.2 / the constitution: confirmation binds
 * to content hashes; the server 409s any other ref). Byte-identical to
 * Python's utf-8 encode + sha256. */
export async function sha256(text: string): Promise<string> {
  const buf = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(text),
  );
  return (
    "sha256:" +
    Array.from(new Uint8Array(buf))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("")
  );
}

type Stream = { source: EventSource; readers: number; opened: number | null; last: number | null; live: boolean };
const streams = new Map<string, Stream>();
// NET-NEW (presentation only): a page that connects is first sent the events the host still keeps, all in one go. They came before the reads
// the page opens with, so they are no news. The first frame of that burst comes with the connection (half a second), the rest without a pause (200 ms).
const RETAINED_START_MS = 500, RETAINED_GAP_MS = 200;

function retained(stream: Stream): boolean {
  if (stream.live) return false;
  const now = Date.now();
  if (now - (stream.last ?? stream.opened ?? now) > (stream.last === null ? RETAINED_START_MS : RETAINED_GAP_MS)) { stream.live = true; return false; }
  stream.last = now;
  return true;
}

/** SSE subscription (contract §5.2): named events, Last-Event-ID handled by
 * the browser's EventSource natively on reconnect. Everyone on the page who listens to one address shares one connection. */
export function subscribe(
  path: string,
  events: string[],
  onEvent: (name: string, envelope: { seq: number; data: Record<string, unknown> }) => void,
  /** `newOnly`: leave out what the host still kept from before the connection (a page whose reads were made with it). */
  { newOnly = false }: { newOnly?: boolean } = {},
): () => void {
  const token = getApiToken();
  const url = new URL(path, window.location.href);
  if (token) url.searchParams.set("access_token", token);
  let stream = streams.get(url.href);
  if (!stream || stream.source.readyState === EventSource.CLOSED) {
    const made: Stream = { source: new EventSource(url), readers: 0, opened: null, last: null, live: false };
    made.source.addEventListener("open", () => { made.opened ??= Date.now(); });
    streams.set(url.href, stream = made);
  }
  const shared = stream;
  shared.readers += 1;
  const heard = events.map(name => {
    const listener = (e: Event) => { if (!(retained(shared) && newOnly)) onEvent(name, JSON.parse((e as MessageEvent).data)); };
    shared.source.addEventListener(name, listener);
    return [name, listener] as const;
  });
  let closed = false;
  return () => {
    if (closed) return;
    closed = true;
    for (const [name, listener] of heard) shared.source.removeEventListener(name, listener);
    if (--shared.readers > 0) return;
    shared.source.close();
    if (streams.get(url.href) === shared) streams.delete(url.href);
  };
}
