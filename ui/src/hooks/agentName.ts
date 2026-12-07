import type { QueryClient } from '@tanstack/react-query';
import type { AgentHome } from '../api/generated';

/** The name the host gives an agent nobody has named, until it has read the agent's purpose (agentogami/hosts/agent_home.py
 * `_display_name`). Home names the agent by its purpose from then on; a page that read the list earlier still has this. */
export const unnamedAgent = 'New agent';

/** N2 (e2e lane A re-test): the Agent page takes the agent's name from the Agents list, which it read when the agent had no
 * purpose yet. Whatever learns that the design moved (the workspace events, a settled designer turn) calls this: while the
 * agent is still "New agent" (or the list does not hold it yet) the list is read again; once it has its name nothing is read. */
export function refreshUnnamedAgent(cache: QueryClient, workspaceId: string): void {
  const unnamed = cache.getQueriesData<AgentHome>({ queryKey: ['agent-home'] }).some(([, home]) => {
    const found = home?.agents.find(agent => agent.workspace_id === workspaceId);
    return found === undefined || found.name === unnamedAgent;
  });
  if (unnamed) void cache.invalidateQueries({ queryKey: ['agent-home'] });
}

/** Re-score 2026-12-02, item 3: a name the person or the designer chose is shown exactly as written, in every language. Only the host's
 * placeholder for an agent nobody has named is a fixed sentence, and only it is said in the person's language. */
export function shownAgentName(name: string, say: (key: 'host.agent.new') => string): string {
  return name === unnamedAgent ? say('host.agent.new') : name;
}
