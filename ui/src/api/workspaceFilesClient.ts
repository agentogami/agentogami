import { ApiFixError, requestJson } from './client';
import type { ProjectView } from './generated';

// 05.10 / reuse homeClient's authenticated request seam for the
// existing host file routes; retain nested paths without treating data as URLs.
const fileRoute = (workspaceId: string, path: string) =>
  `/api/workspaces/${encodeURIComponent(workspaceId)}/files/${path.split('/').map(encodeURIComponent).join('/')}`;

export const workspaceFilesClient = {
  /** The file as it is now; `content` is null when it was never written (asked with `optional`, so that is an answer and no error). */
  read: async (workspaceId: string, path: string): Promise<{ path: string; content: string | null }> => {
    try {
      return await requestJson<{ path: string; content: string | null }>(`${fileRoute(workspaceId, path)}?optional=true`);
    } catch (reason) {
      if (reason instanceof ApiFixError && reason.status === 404) return { path, content: null };
      throw reason;
    }
  },
  /** RF-22: PROJECT.md, derived by the host on every read: the platform's part from engine records, the designer's part apart. */
  project: (workspaceId: string) =>
    requestJson<ProjectView>(`/api/workspaces/${encodeURIComponent(workspaceId)}/project`),
  write: (workspaceId: string, path: string, content: string) =>
    requestJson<{ written: boolean }>(fileRoute(workspaceId, path), {
      method: 'PUT', body: JSON.stringify({ content }), headers: { 'X-Authority': 'brain' },
    }),
};
