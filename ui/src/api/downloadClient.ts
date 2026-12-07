/** Docker feature step 7: "Run it yourself". The server builds the agent's own Docker image and this page asks for it,
 * watches it being built and hands the file over (host `appliance_download.py`). The page never builds anything and
 * never names a path on the server: it shows what the builder read back. */
import { ApiFixError, getApiAuthRevision, requestJson, requestWithAuth } from './client';

export type DownloadStatus = 'off' | 'none' | 'building' | 'ready' | 'failed';
export type DownloadView = {
  configured: boolean;
  builder_running: boolean;
  status: DownloadStatus;
  reason: string | null;
  step: string | null;
  version: string | null;
  current: boolean;
  name: string | null;
  bytes: number | null;
  sha256: string | null;
  built_at: string | null;
  can_build: boolean;
};

const STATUSES: ReadonlyArray<DownloadStatus> = ['off', 'none', 'building', 'ready', 'failed'];
const text = (value: unknown) => value === null || value === undefined || typeof value === 'string';
const count = (value: unknown) => value === null || value === undefined || typeof value === 'number';

export function validDownload(value: unknown): value is DownloadView {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) return false;
  const v = value as Record<string, unknown>;
  return typeof v.configured === 'boolean' && typeof v.builder_running === 'boolean'
    && STATUSES.includes(v.status as DownloadStatus) && text(v.reason) && text(v.step) && text(v.version)
    && typeof v.current === 'boolean' && text(v.name) && count(v.bytes) && text(v.sha256) && text(v.built_at)
    && typeof v.can_build === 'boolean';
}

const base = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}/designer/download`;

async function checked(revision: number, call: Promise<unknown>): Promise<DownloadView> {
  const result = await call;
  if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete download view', 'AbortError');
  if (!validDownload(result)) throw new Error('Download state unavailable');
  return result;
}

export function readDownload(workspaceId: string, signal?: AbortSignal): Promise<DownloadView> {
  return checked(getApiAuthRevision(), requestJson<unknown>(base(workspaceId), { signal, cache: 'no-store' }));
}

/** Ask the server to build this version's image. Asking twice while it builds finds the same build. */
export function buildDownload(workspaceId: string): Promise<DownloadView> {
  return checked(getApiAuthRevision(),
    requestJson<unknown>(`${base(workspaceId)}/build`, { method: 'POST', body: '{}', cache: 'no-store' }));
}

/** The file itself. Studio's reads carry a bearer token, so the browser cannot be sent straight at the address: the
 * answer is read into memory (a few hundred megabytes) and then handed to the browser as a file. */
export async function takeDownload(workspaceId: string, name: string): Promise<void> {
  const response = await requestWithAuth(`${base(workspaceId)}/file`, { cache: 'no-store' });
  if (!response.ok) {
    const body = await response.json().catch(() => undefined);
    throw new ApiFixError(typeof body?.detail === 'string' ? body.detail : `HTTP ${response.status}`, response.status);
  }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
