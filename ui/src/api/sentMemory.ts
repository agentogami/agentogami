/** D9 (e2e lane A): the person's message is shown the moment they send it, and again after a reload while its run is still
 * working (the saved conversation only holds the message once the run has finished). The text is kept in this tab's session
 * storage, keyed by the run that took it, so it is never shared, never sent anywhere and gone when the tab closes. Storage
 * may be blocked: then the message simply shows only until the next reload. */
import { sendingPrefix } from './client';
import { keptRefs } from '../components/sentFiles';
import type { TryOutBody } from './generated';

const key = (runId: string) => `agentogami:sent:${runId}`;

export function rememberSent(runId: string, text: string): void {
  try { sessionStorage.setItem(key(runId), text.slice(0, 20000)); } catch { /* optional */ }
}

export function recallSent(runId: string): string {
  try { return sessionStorage.getItem(key(runId)) ?? ''; } catch { return ''; }
}

/** The attachment refs a message carried, kept the same way, so "send the same message again" sends the same files (a reload keeps them too). */
const filesKey = (runId: string) => `agentogami:sent-files:${runId}`;

export function rememberSentFiles(runId: string, refs: readonly string[]): void {
  if (refs.length === 0) return;
  try { sessionStorage.setItem(filesKey(runId), JSON.stringify(refs)); } catch { /* optional */ }
}

export function recallSentFiles(runId: string): string[] {
  try { return keptRefs(JSON.parse(sessionStorage.getItem(filesKey(runId)) ?? 'null')); } catch { return []; }
}

/** The names of those files, as the host keeps them: the message on the page shows them while its run still works, before the saved
 * conversation does. */
const namesKey = (runId: string) => `agentogami:sent-names:${runId}`;

export function rememberSentNames(runId: string, names: readonly string[]): void {
  if (names.length === 0) return;
  try { sessionStorage.setItem(namesKey(runId), JSON.stringify(names)); } catch { /* optional */ }
}

export function recallSentNames(runId: string): string[] {
  try {
    const kept: unknown = JSON.parse(sessionStorage.getItem(namesKey(runId)) ?? '[]');
    return Array.isArray(kept) ? kept.filter((name): name is string => typeof name === 'string') : [];
  } catch { return []; }
}

/** The Brain's turn this tab just started, said to the browser's other open tabs of the same agent, with the message: the host tells no page of
 * a new turn, and its saved conversation has the message only from the turn's first step on. It goes from tab to tab and is written nowhere
 * on the way; the tab that hears it keeps the message as `rememberSent` does. */
type SentTurn = { workspaceId: string; runId: string; text: string };
const turns = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel('agentogami:sent');

export function tellOtherTabs(turn: SentTurn): void { turns?.postMessage(turn); }

export function onTurnElsewhere(workspaceId: string, heard: () => void): () => void {
  const listener = ({ data }: MessageEvent<SentTurn>) => {
    if (data.workspaceId !== workspaceId) return;
    rememberSent(data.runId, data.text);
    heard();
  };
  turns?.addEventListener('message', listener);
  return () => turns?.removeEventListener('message', listener);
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

/** The try-out's chat the last message went to, per workspace, in this browser, and the version it was sent to ('' when not known), so a
 * reload can go on with it. '' is the workspace's first chat. It is a name, never access: the host asks who owns the workspace each time. */
export type TryChat = { chat: string; version: string };
const tryChatKey = (workspaceId: string) => `agentogami:try-chat:${workspaceId}`;

export function recallTryChat(workspaceId: string): TryChat {
  try {
    const [, chat = '', version = ''] = /^([0-9a-f]{32})(?:\|(.*))?$/.exec(localStorage.getItem(tryChatKey(workspaceId)) ?? '') ?? [];
    return { chat, version };
  } catch { return { chat: '', version: '' }; }
}

export function rememberTryChat(workspaceId: string, { chat, version }: TryChat): void {
  try { localStorage.setItem(tryChatKey(workspaceId), `${chat}|${version}`); } catch { /* the next reload starts a new chat */ }
}

export const newTryChat = (): string => crypto.randomUUID().replaceAll('-', '');
