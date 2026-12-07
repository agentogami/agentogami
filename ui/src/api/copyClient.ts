/** Issue #111 / the owner's copy of their own agent and, in phase 2, sending a copy to another person who must accept. The host decides everything; the page only asks and echoes. */
import { requestJson } from './client';

export type CopyPreview = {
  readonly ok: boolean;
  readonly refusals: readonly string[];
  readonly agent: string | null;
  readonly spec_hash: string | null;
  readonly sources_digest: string | null;
  readonly travel_digest: string | null;
  readonly counts: { readonly documents: number; readonly passages: number };
  readonly consent: { readonly version: string; readonly language: 'en' | 'fa'; readonly text: string; readonly sha256: string } | null;
};
export type CopyResult = { readonly copy_id: string; readonly state: string; readonly workspace_id: string; readonly published_at: string | null };
export type SendPreview = CopyPreview & { readonly with_results: boolean; readonly documents: readonly string[] };
export type OfferSent = { readonly offer_id: string; readonly state: string; readonly expires_at: string };
export type ReceivedOffer = { readonly offer_id: string; readonly agent: string | null; readonly documents: number; readonly state: string; readonly expires_at: string };
export type SentOffer = { readonly offer_id: string; readonly agent: string | null; readonly recipient: string | null; readonly state: string; readonly expires_at: string; readonly created_at: string; readonly refusal_code: string | null };
export type OfferScreen = { readonly offer_id: string; readonly state: string; readonly available: boolean; readonly agent: string | null; readonly documents: readonly string[]; readonly with_results?: boolean;
  readonly expires_at: string; readonly consent: { readonly version: string; readonly language: 'en' | 'fa'; readonly text: string; readonly sha256: string } | null };
export type AdminCopyRow = {
  readonly copy_id: string; readonly state: string; readonly source_workspace_id: string; readonly target_workspace_id: string;
  readonly refusal_code: string | null; readonly counts: Record<string, number>; readonly created_at: string; readonly published_at: string | null;
};

const base = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}/copies`;

export const copyClient = {
  preview: (workspaceId: string, language: 'en' | 'fa', signal?: AbortSignal) =>
    requestJson<CopyPreview>(`${base(workspaceId)}/preview`, { method: 'POST', body: JSON.stringify({ language }), signal }),
  start: (workspaceId: string, body: { request_key: string; spec_hash: string; sources_digest: string; travel_digest: string; consent_sha256: string; language: 'en' | 'fa' }) =>
    requestJson<CopyResult>(base(workspaceId), { method: 'POST', body: JSON.stringify(body) }),
  admin: (signal?: AbortSignal) => requestJson<{ copies: AdminCopyRow[] }>('/api/admin/agent-copies', { signal }),
  previewSend: (workspaceId: string, email: string, language: 'en' | 'fa') =>
    requestJson<SendPreview>(`${base(workspaceId)}/preview`, { method: 'POST', body: JSON.stringify({ language, email }) }),
  send: (workspaceId: string, body: { email: string; request_key: string; spec_hash: string; sources_digest: string; travel_digest: string; consent_sha256: string; language: 'en' | 'fa'; rights_confirmed: boolean }) =>
    requestJson<OfferSent>(base(workspaceId), { method: 'POST', body: JSON.stringify(body) }),
  offers: (signal?: AbortSignal) => requestJson<{ received: ReceivedOffer[]; sent: SentOffer[] }>('/api/copy-offers', { signal }),
  offer: (offerId: string, language: 'en' | 'fa', signal?: AbortSignal) => requestJson<OfferScreen>(`/api/copy-offers/${encodeURIComponent(offerId)}?language=${language}`, { signal }),
  accept: (offerId: string, body: { consent_sha256: string; language: 'en' | 'fa' }) => requestJson<CopyResult>(`/api/copy-offers/${encodeURIComponent(offerId)}/accept`, { method: 'POST', body: JSON.stringify(body) }),
  decline: (offerId: string) => requestJson<{ offer_id: string; state: string }>(`/api/copy-offers/${encodeURIComponent(offerId)}/decline`, { method: 'POST' }),
  revoke: (offerId: string) => requestJson<{ offer_id: string; state: string }>(`/api/copy-offers/${encodeURIComponent(offerId)}/revoke`, { method: 'POST' }),
};
