/** whether the client's staff are emailed when a live agent waits for them. Set only by a signed-in staff member; the host
 * checks that the address is on the mail account card's own list of allowed recipients. */
import { ApiFixError, requestJson, requestWithAuth } from './client';

export type NoticeAccount = { ref: string; allowed_recipients: string[] };
export type LiveNoticesView = {
  on: boolean; account: string | null; address: string | null; accounts: NoticeAccount[];
  set_by?: string | null; set_at?: string | null;
};
export type LiveNoticesBody = { on: boolean; account?: string; address?: string };
export type LiveNoticesResult = { kind: 'saved'; view: LiveNoticesView } | { kind: 'refused'; code: string | null };

const path = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}/live-notices`;

export const liveNoticesClient = {
  read: (workspaceId: string, signal?: AbortSignal) => requestJson<LiveNoticesView>(path(workspaceId), { signal, cache: 'no-store' }),
  save: async (workspaceId: string, body: LiveNoticesBody): Promise<LiveNoticesResult> => {
    const response = await requestWithAuth(path(workspaceId), { method: 'PUT', body: JSON.stringify(body) });
    const json = await response.json().catch(() => undefined) as (LiveNoticesView & { code?: string }) | undefined;
    if (response.status === 200 && json) return { kind: 'saved', view: json };
    if (response.status === 422) return { kind: 'refused', code: typeof json?.code === 'string' ? json.code : null };
    throw new ApiFixError(`HTTP ${response.status}`, response.status);
  },
};
