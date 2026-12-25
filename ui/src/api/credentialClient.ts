/** 04.88: browser-only write-only card transport through the ONE auth seam. */
import { ApiFixError, getApiAuthRevision, requestJson, requestWithAuth } from './client';
import { notifyBlueprintChanged } from './blueprintClient';

export type CredentialKind = 'postgresql' | 'mysql' | 'http' | 'ssh' | 'smtp';
/** a mail account card's nonsecret half, entered by the client on the card (the password is its sealed value). */
export type MailDestination = {
  host: string; port: number; security: 'starttls' | 'tls'; sender: string; username?: string | null;
  allowed_recipients: string[];
};
export type DatabaseDestination = {
  host: string; port: number; database: string; schema: string; driver: 'postgresql' | 'mysql';
  ssh?: { credential: string; credential_version: string; bastion_host: string; bastion_port: number;
    host_key: string; target_ip: string };
};
/** where an API key is sent, `scheme://host:port`, as the host normalised it; or the custom tool (its exact code) whose
 * code gets it, with the hosts it says it reaches. The host adds it to the card; the model never does. */
export type KeyDestination = { origin: string } | { tool: string; hosts: string[] };
export type ConnectionNeed = { service: string; ref: string; kind: CredentialKind; scope: string; destination?: DatabaseDestination | MailDestination | KeyDestination };
export type CredentialMetadata = { ref: string; kind: CredentialKind; revision: number;
  verified_read_only_at: string | null; destination: DatabaseDestination | MailDestination | KeyDestination | null;
  /** what the last check found: null (none yet), `ok`, or the kind of the failure (`key_not_checked` is none). */
  last_test?: string | null;
  /** the owner's word that this database belongs only to this client (absent on a host that predates it). */
  dedicated?: boolean;
  /** how many marks and unmarks this credential has had; a mark request names the count it saw, so a stale one changes nothing. */
  dedicated_mark?: number;
  /** Who entered the current value: the owner's own id, or `helper:<link>` (05.56). The owner does not mark a helper's login. */
  entered_by?: string | null };
// `message` is the host's plain sentence for the connection stage that failed (no secret, no address), when it names one.
// `tables`: how many tables a passed database check saw in the schema.
type Probe = { ok: boolean; error: string | null; message?: string; tables?: number };
export type DatabaseMetadata = Probe & { metadata: unknown; untrusted: true };
const refPattern = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
/** Sent after the person's click stored or tested a key: the page asks again whether a key is still wanted. */
export const credentialChangedEvent = 'agentogami:credential-changed';
function notifyCredentialChanged(): void {
  notifyBlueprintChanged();
  window.dispatchEvent(new Event(credentialChangedEvent));
}
const kinds: readonly string[] = ['postgresql', 'mysql', 'http', 'ssh', 'smtp'];
const hostPattern = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+$/;

/** the mail account's typed destination as the server checks it (credential_routes.check_smtp_destination). */
export function mailDestination(value: unknown): MailDestination | null {
  if (!object(value) || !keys(value, ['host', 'port', 'security', 'sender', 'username', 'allowed_recipients']) ||
      typeof value.host !== 'string' || value.host.length > 253 || !hostPattern.test(value.host) ||
      !Number.isSafeInteger(value.port) || Number(value.port) < 1 || Number(value.port) > 65535 ||
      (value.security !== 'starttls' && value.security !== 'tls') ||
      typeof value.sender !== 'string' || !value.sender.includes('@') || value.sender.length > 254 ||
      !(value.username === undefined || value.username === null || (typeof value.username === 'string' && value.username.length <= 254)) ||
      !Array.isArray(value.allowed_recipients) || value.allowed_recipients.length < 1 || value.allowed_recipients.length > 100 ||
      value.allowed_recipients.some(item => typeof item !== 'string' || !item.includes('@') || item.length > 254)) return null;
  return value as MailDestination;
}
const originPattern = /^https?:\/\/[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?:[0-9]{1,5}$/;
/** an API key's destination, or null. */
export function keyDestination(value: unknown): KeyDestination | null {
  if (object(value) && keys(value, ['origin']) && typeof value.origin === 'string' && originPattern.test(value.origin)) return value as KeyDestination;
  return object(value) && keys(value, ['tool', 'hosts']) && typeof value.tool === 'string' && /^agentogami_tool_[0-9a-f]{64}$/.test(value.tool)
    && Array.isArray(value.hosts) && value.hosts.length > 0 && value.hosts.every(host => typeof host === 'string' && host.length <= 253)
    ? value as KeyDestination : null;
}
function sameKeyDestination(a: KeyDestination | null, b: KeyDestination | null): boolean {
  if (!a || !b) return !a && !b;
  if ('origin' in a || 'origin' in b) return 'origin' in a && 'origin' in b && a.origin === b.origin;
  return a.tool === b.tool && a.hosts.length === b.hosts.length && a.hosts.every((host, index) => host === b.hosts[index]);
}
/** the words of a key's destination for a person: the address, or the hosts a custom tool says it reaches. */
export function destinationWords(destination: KeyDestination): string {
  return 'origin' in destination ? destination.origin : destination.hosts.join(', ');
}
const object = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const keys = (value: Record<string, unknown>, allowed: string[]) => Object.keys(value).every(key => allowed.includes(key));

export function connectionNeed(value: unknown): ConnectionNeed | null {
  if (!object(value) || !keys(value, ['service', 'ref', 'kind', 'scope', 'destination']) ||
      typeof value.service !== 'string' || !value.service.trim() || value.service.length > 200 ||
      typeof value.scope !== 'string' || !value.scope.trim() || value.scope.length > 512 ||
      typeof value.ref !== 'string' || !refPattern.test(value.ref) ||
      typeof value.kind !== 'string' || !kinds.includes(value.kind)) return null;
  if (value.kind === 'postgresql' || value.kind === 'mysql') {
    const d = value.destination;
    // the designer asks for the card with no destination; the client enters the database's address on it
    if (d === undefined || d === null) return value as ConnectionNeed;
    if (!object(d) || !keys(d, ['host', 'port', 'database', 'schema', 'driver', 'ssh']) ||
        typeof d.host !== 'string' || !d.host || d.host.length > 253 || /[\/\\@, %\r\n\t]/.test(d.host) ||
        !Number.isSafeInteger(d.port) || Number(d.port) < 1 || Number(d.port) > 65535 ||
        typeof d.database !== 'string' || !d.database || d.database.length > 128 ||
        typeof d.schema !== 'string' || !d.schema || d.schema.length > 128 || d.driver !== value.kind) return null;
    if (d.ssh !== undefined && d.ssh !== null) {
      const ssh = d.ssh;
      if (!object(ssh) || !keys(ssh, ['credential', 'credential_version', 'bastion_host', 'bastion_port', 'host_key', 'target_ip']) ||
          typeof ssh.credential !== 'string' || !refPattern.test(ssh.credential) || ssh.credential === value.ref ||
          typeof ssh.credential_version !== 'string' || !/^(0|[1-9][0-9]*)$/.test(ssh.credential_version) ||
          typeof ssh.bastion_host !== 'string' || !ssh.bastion_host || ssh.bastion_host.length > 253 ||
          /[\/\\@, %\r\n\t]/.test(ssh.bastion_host) || !Number.isSafeInteger(ssh.bastion_port) ||
          Number(ssh.bastion_port) < 1 || Number(ssh.bastion_port) > 65535 ||
          typeof ssh.host_key !== 'string' || ssh.host_key.length > 128 ||
          typeof ssh.target_ip !== 'string' || ssh.target_ip.length > 45) return null;
    }
  } else if (value.kind === 'smtp') {
    // the designer asks for the card with no destination; the client enters the account on it
    if (value.destination !== undefined && value.destination !== null && !mailDestination(value.destination)) return null;
  } else if (value.kind === 'http') {
    if (value.destination !== undefined && value.destination !== null && !keyDestination(value.destination)) return null;
  } else if (value.destination !== undefined && value.destination !== null) return null;
  return value as ConnectionNeed;
}

const identifierPattern = /^[a-zA-Z_][a-zA-Z0-9_]*$/;
/** a database's address as the client typed it on the card, checked as the server checks it (credential_routes.
 * check_destination, adapters/sql SqlDestination), or null when a field is missing or not of its form. */
export function typedDatabase(form: { host: string; port: string; database: string; schema: string },
  driver: 'postgresql' | 'mysql'): DatabaseDestination | null {
  const host = form.host.trim(), database = form.database.trim(), schema = form.schema.trim(), port = Number(form.port.trim());
  // the engines' name limits (credential_routes.DATABASE_NAME_LIMITS), and an IPv6 literal as the host takes one
  const limit = driver === 'mysql' ? 64 : 63;
  const named = host.includes(':') ? /^[0-9A-Fa-f:.]+$/.test(host) : /^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$/.test(host);
  if (host.length > 253 || !named ||
      !Number.isSafeInteger(port) || port < 1 || port > 65535 || database.length > limit || schema.length > limit ||
      !identifierPattern.test(database) || !identifierPattern.test(schema)) return null;
  return { host, port, database, schema, driver };
}

/** The database destination of a need, or undefined for a key, a bastion or a mail account. */
export function databaseOf(need: { kind: CredentialKind; destination?: DatabaseDestination | MailDestination | KeyDestination | null }): DatabaseDestination | undefined {
  return (need.kind === 'postgresql' || need.kind === 'mysql') && need.destination ? need.destination as DatabaseDestination : undefined;
}

export function credentialMatches(need: ConnectionNeed, current: CredentialMetadata): boolean {
  if (need.ref !== current.ref || need.kind !== current.kind) return false;
  // a mail account's destination is the client's own entry on the card, so any stored one is this card's
  if (need.kind === 'smtp') return true;
  // an API key is this card's only for the address the card shows (a key entered for another one is asked for again)
  if (need.kind === 'http') return sameKeyDestination(keyDestination(need.destination), keyDestination(current.destination));
  const requested = need.destination as DatabaseDestination | undefined;
  const stored = current.destination as DatabaseDestination | null;
  // a database card with no destination is the client's own entry on it, so any stored address is this card's
  if (!requested && (need.kind === 'postgresql' || need.kind === 'mysql')) return !!stored;
  if (!requested || !stored) return !requested && !stored;
  if (!(['host', 'port', 'database', 'schema', 'driver'] as const).every(key => requested[key] === stored[key])) return false;
  const ssh = requested.ssh;
  const savedSsh = stored.ssh;
  if (!ssh || !savedSsh) return !ssh && !savedSsh;
  return (['credential', 'credential_version', 'bastion_host', 'bastion_port', 'host_key', 'target_ip'] as const)
    .every(key => ssh[key] === savedSsh[key]);
}

function path(ref: string): string {
  if (!refPattern.test(ref)) throw new Error('Invalid credential ref');
  return `/api/credentials/${encodeURIComponent(ref)}`;
}

let together: { revision: number; read: Promise<CredentialMetadata[]> } | null = null;
/** The read the cards of one conversation open with: they open together, so they share the one on its way (what is saved, never a value).
 * No card ends it for the others. After its own action a card asks for itself (`listCredentials`). */
export function listCredentialsTogether(): Promise<CredentialMetadata[]> {
  const revision = getApiAuthRevision();
  if (together?.revision === revision) return together.read;
  const mine = { revision, read: listCredentials(new AbortController().signal).finally(() => { if (together === mine) together = null; }) };
  together = mine;
  return mine.read;
}

export async function listCredentials(signal: AbortSignal): Promise<CredentialMetadata[]> {
  const listed = await requestJson<{ credentials: CredentialMetadata[] }>('/api/credentials', { signal, cache: 'no-store' });
  // a sign-in grant of an MCP server is custody's own row (kind `mcp_oauth`); no card here reads or writes it, and the
  // sign-in card has its own status route.
  const result = { credentials: Array.isArray(listed.credentials) ? listed.credentials.filter(row => !object(row) || row.kind !== ('mcp_oauth' as string)) : listed.credentials };
  if (!Array.isArray(result.credentials) || result.credentials.some(row => !object(row) ||
      typeof row.ref !== 'string' || !refPattern.test(row.ref) || !kinds.includes(row.kind) ||
      !Number.isSafeInteger(row.revision) || row.revision < 0 ||
      !('destination' in row) || !connectionNeed({ service: 'Stored credential', scope: 'Destination binding',
        ref: row.ref, kind: row.kind, destination: row.destination }) ||
      !(row.verified_read_only_at === null || typeof row.verified_read_only_at === 'string') ||
      !(row.dedicated === undefined || typeof row.dedicated === 'boolean') ||
      !(row.dedicated_mark === undefined || Number.isSafeInteger(row.dedicated_mark)))) throw new Error('Invalid credential metadata');
  return result.credentials;
}

/** the host refused the database address as one it never dials (a private or local network). */
export class AddressNotPublic extends Error {}
/** a database address in words, as the card shows it. */
export function addressWords(destination: DatabaseDestination): string {
  return `${destination.host}:${destination.port} / ${destination.database} / ${destination.schema}`;
}
/** `value` null: a stored database login is kept (the host allows that for a change of schema alone). */
export async function storeCredential(need: ConnectionNeed, value: string | null, revision: number | null, signal: AbortSignal,
  entered?: MailDestination | DatabaseDestination): Promise<void> {
  const destination = entered ?? need.destination;
  try {
    const response = await requestWithAuth(path(need.ref), { method: 'PUT', signal, cache: 'no-store',
      body: JSON.stringify({ ...(value === null ? {} : { value }), kind: need.kind, expected_revision: revision,
        ...(destination ? { destination } : {}) }) });
    // Do not read/echo server errors, which might contain a submitted value; only the host's one fixed code is read
    if (response.status === 422 && (await response.json().catch(() => null))?.detail === 'database_address_not_public') {
      throw new AddressNotPublic();
    }
    if (response.status !== 204) throw new Error('Credential was not saved');
  } finally { notifyCredentialChanged(); }
}
/** the owner marks (or unmarks) a stored database "this database belongs only to this client". No value is sent; the
 * request names the revision and the count of marks it saw. */
export async function setDedicated(ref: string, revision: number, mark: number, dedicated: boolean, signal: AbortSignal): Promise<void> {
  try {
    const response = await requestWithAuth(`${path(ref)}/dedicated`, { method: 'POST', signal, cache: 'no-store',
      body: JSON.stringify({ dedicated, expected_revision: revision, expected_mark: mark }) });
    if (response.status !== 204) throw new Error('The mark was not saved');
  } finally { notifyBlueprintChanged(); }
}
export async function testCredential(ref: string, revision: number, signal: AbortSignal): Promise<Probe> {
  try {
    return await requestJson<Probe>(`${path(ref)}/test?expected_revision=${revision}`, { method: 'POST', signal, cache: 'no-store' });
  } catch (failure) {
    // too many tests in a minute: nothing was sent, the credential is as it was, and the host's sentence says when to go on
    if (failure instanceof ApiFixError && failure.status === 429) return { ok: false, error: null, message: failure.message };
    throw failure;
  } finally { notifyCredentialChanged(); }
}
export async function readCredentialMetadata(ref: string, revision: number, signal: AbortSignal): Promise<DatabaseMetadata> {
  try {
    return await requestJson<DatabaseMetadata>(`${path(ref)}/metadata?expected_revision=${revision}`, { method: 'POST', signal, cache: 'no-store' });
  } catch (failure) {
    if (failure instanceof ApiFixError && failure.status === 429)   // as for a test: nothing was sent
      return { ok: false, error: null, message: failure.message, metadata: null, untrusted: true };
    throw failure;
  }
}


/** a connected MCP server that asks for a sign-in is a card of kind `http` whose ref is `mcp_<name>_oauth`; there is no value to enter. */
export function mcpSignInName(need: ConnectionNeed): string | null {
  return need.kind === 'http' ? /^mcp_([a-z][a-z0-9_]{0,31})_oauth$/.exec(need.ref)?.[1] ?? null : null;
}
export type McpSignInState = 'signed_out' | 'pending' | 'ready' | 'needs_sign_in';
export type McpSignInStatus = { state: McpSignInState; host: string; can_sign_in: boolean; scope: string | null };
const mcpStates: readonly string[] = ['signed_out', 'pending', 'ready', 'needs_sign_in'];

export async function mcpSignInStatus(name: string, signal: AbortSignal): Promise<McpSignInStatus> {
  const result = await requestJson<McpSignInStatus>(`/api/mcp-oauth/${encodeURIComponent(name)}`, { signal, cache: 'no-store' });
  if (!object(result) || typeof result.state !== 'string' || !mcpStates.includes(result.state) || typeof result.host !== 'string' ||
      typeof result.can_sign_in !== 'boolean') throw new Error('Invalid sign-in status');
  return result;
}
/** Starts the sign-in. The address to go to is the server's own sign-in page; `message` is the platform's plain refusal. */
export async function startMcpSignIn(name: string, returnTo: string, signal: AbortSignal): Promise<{ url: string } | { message: string }> {
  const response = await requestWithAuth(`/api/mcp-oauth/${encodeURIComponent(name)}/start`, {
    method: 'POST', signal, cache: 'no-store', body: JSON.stringify({ return_to: returnTo }) });
  const body = await response.json().catch(() => undefined) as { authorize_url?: unknown; message?: unknown } | undefined;
  if (response.ok && typeof body?.authorize_url === 'string' && /^https?:\/\//.test(body.authorize_url)) return { url: body.authorize_url };
  return { message: typeof body?.message === 'string' ? body.message : '' };
}

/** a key the person pasted into a chat, held in their vault until their own click uses it for a connection or deletes it. The
 * host put a reference in the message in its place (`[key stored: <kind>, ref pasted_<16 hex>]`, hosts/pasted_keys.py); the value
 * never comes back to the browser. */
export type PastedKey = { ref: string; revision: number; stored_at: string };
const pastedPattern = /\[key stored: ([^\]\n]{1,80}?), ref (pasted_[0-9a-f]{16})\]/g;
/** The references the host left in a message, in order. */
export function pastedKeysIn(text: string): { label: string; ref: string }[] {
  return [...text.matchAll(pastedPattern)].map(match => ({ label: match[1], ref: match[2] }));
}
/** `text` with each reference shown as `say(label)` (the ref is the host's handle, not words for a person). */
export function showPastedKeys(text: string, say: (label: string) => string): string {
  return text.replace(pastedPattern, (_all, label: string) => say(label));
}
export async function listPastedKeys(signal: AbortSignal): Promise<PastedKey[]> {
  const listed = await requestJson<{ pasted: PastedKey[] }>('/api/credentials/pasted', { signal, cache: 'no-store' });
  if (!Array.isArray(listed.pasted) || listed.pasted.some(row => !object(row) || typeof row.ref !== 'string'
      || !/^pasted_[0-9a-f]{16}$/.test(row.ref) || !Number.isSafeInteger(row.revision))) throw new Error('Invalid pasted keys');
  return listed.pasted;
}
/** The person's click "use it for <connection>": the host stores the pasted key as that connection's key, as if typed on its card. */
export async function usePastedKey(ref: string, target: string, revision: number | null, signal: AbortSignal): Promise<void> {
  try {
    const response = await requestWithAuth(`${path(ref)}/use`, { method: 'POST', signal, cache: 'no-store',
      body: JSON.stringify({ ref: target, expected_revision: revision }) });
    if (response.status !== 204) throw new Error('The key was not used');
  } finally { notifyCredentialChanged(); }
}
export async function deletePastedKey(ref: string, signal: AbortSignal): Promise<void> {
  const response = await requestWithAuth(path(ref), { method: 'DELETE', signal, cache: 'no-store' });
  if (response.status !== 204) throw new Error('The key was not deleted');
}
