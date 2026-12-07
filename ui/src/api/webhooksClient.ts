/** the Webhooks panel's calls (`agentogami/hosts/webhooks.py`). The page shows what the host says. A trigger's signing secret is
 * returned once by `createWebhook` and `rotateWebhookSecret` and is never kept here (no cache, no storage): the caller holds it in
 * component state until the person dismisses it. */
import { ApiFixError, requestWithAuth } from './client';

export type WebhooksState = 'off' | 'no_build' | 'customer_agent' | 'not_live' | 'ready';
export type WebhookDelivery = { id: string; at: string; outcome: 'accepted' | 'failed' | 'refused'; reason: string | null; run_id: string | null };
export type Webhook = {
  trigger_id: string; name: string; instruction: string; fields: string[]; enabled: boolean; created_at: string;
  secret_rotated: boolean; path: string; url: string | null; deliveries: WebhookDelivery[];
};
export type WebhookLimits = { triggers: number; body_bytes: number; window_s: number; per_minute: number };
export type WebhooksView = { state: WebhooksState; triggers: Webhook[]; limits: WebhookLimits };
export type MadeWebhook = { trigger: Webhook; secret: string };

const STATES: ReadonlyArray<WebhooksState> = ['off', 'no_build', 'customer_agent', 'not_live', 'ready'];
const OUTCOMES = ['accepted', 'failed', 'refused'];
const isObject = (value: unknown): value is Record<string, unknown> => value !== null && typeof value === 'object' && !Array.isArray(value);
const text = (value: unknown): value is string => typeof value === 'string';
const nullableText = (value: unknown) => value === null || value === undefined || typeof value === 'string';
const count = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value) && value >= 0;

export class WebhooksError extends ApiFixError {}

function readDelivery(value: unknown): WebhookDelivery | null {
  if (!isObject(value) || !text(value.id) || !text(value.at) || !OUTCOMES.includes(value.outcome as string)
    || !nullableText(value.reason) || !nullableText(value.run_id)) return null;
  return { id: value.id, at: value.at, outcome: value.outcome as WebhookDelivery['outcome'],
    reason: (value.reason as string | null | undefined) ?? null, run_id: (value.run_id as string | null | undefined) ?? null };
}

export function readWebhook(value: unknown): Webhook | null {
  if (!isObject(value) || !text(value.trigger_id) || !text(value.name) || !text(value.instruction) || !text(value.path)
    || typeof value.enabled !== 'boolean' || !text(value.created_at) || !nullableText(value.url) || !Array.isArray(value.fields)) return null;
  return { trigger_id: value.trigger_id, name: value.name, instruction: value.instruction, path: value.path, enabled: value.enabled,
    created_at: value.created_at, url: (value.url as string | null | undefined) ?? null, secret_rotated: value.secret_rotated === true,
    fields: value.fields.filter(text),
    deliveries: Array.isArray(value.deliveries) ? value.deliveries.map(readDelivery).filter((item): item is WebhookDelivery => item !== null) : [] };
}

/** The host's answer, or null when it is not this shape (an older host): the panel then says it cannot be read. */
export function readWebhooksView(value: unknown): WebhooksView | null {
  if (!isObject(value) || !STATES.includes(value.state as WebhooksState) || !Array.isArray(value.triggers) || !isObject(value.limits)) return null;
  const { triggers, body_bytes, window_s, per_minute } = value.limits;
  if (!count(triggers) || !count(body_bytes) || !count(window_s) || !count(per_minute)) return null;
  return { state: value.state as WebhooksState, limits: { triggers, body_bytes, window_s, per_minute },
    triggers: value.triggers.map(readWebhook).filter((item): item is Webhook => item !== null) };
}

async function call(path: string, init?: RequestInit): Promise<unknown> {
  const response = await requestWithAuth(path, { cache: 'no-store', ...init });
  const body: unknown = response.status === 204 ? undefined : await response.json().catch(() => undefined);
  if (!response.ok) {
    const detail = isObject(body) ? body.detail : undefined;
    const code = isObject(detail) && text(detail.code) ? detail.code : undefined;
    throw new WebhooksError(`HTTP ${response.status}`, response.status, undefined, code);
  }
  return body;
}

const root = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}/webhooks`;

export async function listWebhooks(workspaceId: string, signal?: AbortSignal): Promise<WebhooksView> {
  const view = readWebhooksView(await call(root(workspaceId), { signal }));
  if (!view) throw new WebhooksError('Webhooks unavailable', 502);
  return view;
}

function made(body: unknown): MadeWebhook {
  const trigger = isObject(body) ? readWebhook(body.trigger) : null;
  if (!trigger || !isObject(body) || !text(body.secret) || body.secret === '') throw new WebhooksError('Webhook not saved', 502);
  return { trigger, secret: body.secret };
}

export async function createWebhook(workspaceId: string, input: { name: string; instruction: string; fields: string[] }): Promise<MadeWebhook> {
  return made(await call(root(workspaceId), { method: 'POST', body: JSON.stringify(input) }));
}

export async function setWebhookEnabled(workspaceId: string, triggerId: string, enabled: boolean): Promise<Webhook> {
  const body = await call(`${root(workspaceId)}/${encodeURIComponent(triggerId)}`, { method: 'PATCH', body: JSON.stringify({ enabled }) });
  const trigger = isObject(body) ? readWebhook(body.trigger) : null;
  if (!trigger) throw new WebhooksError('Webhook not saved', 502);
  return trigger;
}

export async function deleteWebhook(workspaceId: string, triggerId: string): Promise<void> {
  await call(`${root(workspaceId)}/${encodeURIComponent(triggerId)}`, { method: 'DELETE' });
}

export async function rotateWebhookSecret(workspaceId: string, triggerId: string): Promise<MadeWebhook> {
  return made(await call(`${root(workspaceId)}/${encodeURIComponent(triggerId)}/secret`, { method: 'POST' }));
}
