/** D9 (e2e lane A): the person's message is shown the moment they send it, and again after a reload while its run is still
 * working (the saved conversation only holds the message once the run has finished). The text is kept in this tab's session
 * storage, keyed by the run that took it, so it is never shared, never sent anywhere and gone when the tab closes. Storage
 * may be blocked: then the message simply shows only until the next reload. */
import { sendingPrefix } from './client';
import type { TryOutBody } from './generated';

const key = (runId: string) => `agentogami:sent:${runId}`;

export function rememberSent(runId: string, text: string): void {
  try { sessionStorage.setItem(key(runId), text.slice(0, 20000)); } catch { /* optional */ }
}

export function recallSent(runId: string): string {
  try { return sessionStorage.getItem(key(runId)) ?? ''; } catch { return ''; }
}

/**  (3): the Try message whose send has not been answered yet, kept per workspace in this tab until the host takes it, so a
 * reload in between sends exactly that again. The host answers a repeated request key with the same run, never a second one. Only
 * the person's own message, its request key and its attachment ids are kept, and a change of who is signed in forgets them
 * (client.ts `forgetPerPersonMemory`). */
export type KeptSend = { body: TryOutBody; origin?: 'explicit-work' };
const sendingKey = (workspaceId: string) => `${sendingPrefix}${workspaceId}`;

export function keepSending(workspaceId: string, kept: KeptSend | null): void {
  try {
    if (kept) sessionStorage.setItem(sendingKey(workspaceId), JSON.stringify(kept));
    else sessionStorage.removeItem(sendingKey(workspaceId));
  } catch { /* optional */ }
}

export function recallSending(workspaceId: string): KeptSend | null {
  try {
    const kept = JSON.parse(sessionStorage.getItem(sendingKey(workspaceId)) ?? 'null') as KeptSend | null;
    const body = kept?.body;
    if (!body || typeof body.input !== 'string' || typeof body.request_key !== 'string' || !body.request_key) return null;
    if (body.attachment_refs !== undefined && !(Array.isArray(body.attachment_refs) && body.attachment_refs.every(ref => typeof ref === 'string'))) return null;
    return { body, origin: kept.origin === 'explicit-work' ? 'explicit-work' : undefined };
  } catch { return null; }
}

/** The try-out's current chat, per workspace, in this browser. '' is the workspace's first one; "Reset chat" starts another, so the agent
 * answers with nothing of the chat before. It is a name, never access: the host asks who owns the workspace each time. */
const tryChatKey = (workspaceId: string) => `agentogami:try-chat:${workspaceId}`;

export function recallTryChat(workspaceId: string): string {
  try {
    const kept = localStorage.getItem(tryChatKey(workspaceId)) ?? '';
    return /^[0-9a-f]{32}$/.test(kept) ? kept : '';
  } catch { return ''; }
}

export function newTryChat(workspaceId: string): string {
  const chat = crypto.randomUUID().replaceAll('-', '');
  try { localStorage.setItem(tryChatKey(workspaceId), chat); } catch { /* it lasts until the next reload */ }
  return chat;
}
