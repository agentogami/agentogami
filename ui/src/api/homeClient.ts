import { requestJson } from './client';
import type { AgentHome, AgentName, AgentNameBody, HomeDigest } from './generated';

export const homeClient = {
  read: (signal?: AbortSignal) => requestJson<AgentHome>('/api/home', { signal }),
  /** Slice 12: the numbers of every live agent in one call: the Conversations strip's own read, bounded by the host. */
  digest: (period: HomeDigest['period'], signal?: AbortSignal) => requestJson<HomeDigest>(
    `/api/home/digest?period=${encodeURIComponent(period)}`, { signal, cache: 'no-store' }),
  create: () => requestJson<{ workspace_id: string }>('/api/workspaces', { method: 'POST', body: '{}' }),
  rename: (workspaceId: string, body: AgentNameBody) => requestJson<AgentName>(
    `/api/workspaces/${encodeURIComponent(workspaceId)}/name`, { method: 'PUT', body: JSON.stringify(body) }),
};
