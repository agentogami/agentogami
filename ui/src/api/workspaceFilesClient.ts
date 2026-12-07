import { requestJson } from './client';
import type { ProjectView } from './generated';

// 05.10 / reuse homeClient's authenticated request seam for the
// existing host file routes; retain nested paths without treating data as URLs.
const fileRoute = (workspaceId: string, path: string) =>
  `/api/workspaces/${encodeURIComponent(workspaceId)}/files/${path.split('/').map(encodeURIComponent).join('/')}`;

export const workspaceFilesClient = {
  read: (workspaceId: string, path: string) =>
    requestJson<{ path: string; content: string }>(fileRoute(workspaceId, path)),
  /** RF-22: PROJECT.md, derived by the host on every read: the platform's part from engine records, the designer's part apart. */
  project: (workspaceId: string) =>
    requestJson<ProjectView>(`/api/workspaces/${encodeURIComponent(workspaceId)}/project`),
  write: (workspaceId: string, path: string, content: string) =>
    requestJson<{ written: boolean }>(fileRoute(workspaceId, path), {
      method: 'PUT', body: JSON.stringify({ content }), headers: { 'X-Authority': 'brain' },
    }),
};
