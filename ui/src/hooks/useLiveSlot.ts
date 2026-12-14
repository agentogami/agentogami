import { useQuery } from '@tanstack/react-query';
import { homeClient } from '../api/homeClient';
import type { AccountStatus } from '../api/billingClient';
import type { AgentHome } from '../api/generated';
import { useApiAuthRevision } from './useApiAuthRevision';
import { useBillingStatus } from './useBilling';

export type LiveSlot = {
  /** True only when Studio has read both the plan's number of live agents and the account's live agents, and the other live agents
   * already use every one of them: a Go live (or a Start) of this agent would be refused by the plan. Unknown is never full. */
  full: boolean;
  /** The plan's number of live agents, when the plan says one. */
  limit: number | null;
  /** The account's other live agents (the ones holding the plan's slots), by the Agents list's own read. */
  holders: { workspace_id: string; name: string }[];
};

const NONE: LiveSlot = { full: false, limit: null, holders: [] };

/** The plan's live agents (`features.live_agents` in the billing status), or null when the plan names no number. */
export function liveLimitOf(status: AccountStatus | undefined): number | null {
  const value = status?.features?.live_agents ?? status?.plan?.features?.live_agents;
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : null;
}

/** Whether `workspaceId` can be put live on the plan's free live slots, from two reads Studio already makes: the billing status (the
 * plan's `live_agents`) and the Agents list (`GET /api/home`, which agents are live). It only warns before the click: the host still
 * decides, and a billing-off host, a team member or a read that failed is never "full". */
export function slotOf(workspaceId: string, limit: number | null, home: AgentHome | undefined): LiveSlot {
  if (limit === null || !home) return NONE;
  const holders = home.agents.filter(agent => agent.status === 'live' && agent.workspace_id !== workspaceId)
    .map(agent => ({ workspace_id: agent.workspace_id, name: agent.name }));
  return { full: holders.length >= limit, limit, holders };
}

export function useLiveSlot(workspaceId: string): LiveSlot {
  const revision = useApiAuthRevision();
  const status = useBillingStatus();
  const limit = liveLimitOf(status.data);
  const home = useQuery({ queryKey: ['agent-home', revision], retry: false, enabled: limit !== null, queryFn: ({ signal }) => homeClient.read(signal) });
  return slotOf(workspaceId, limit, home.data);
}
