import { useQuery } from '@tanstack/react-query';
import { homeClient } from '../api/homeClient';
import { useHostText } from '../components/hostPhrases';
import { useText } from '../i18n';
import { useApiAuthRevision } from './useApiAuthRevision';

/** The agent's name for the page title and the brain's "Focused on" chip: from the Agents list (the cache key the page, Home and the
 * Versions tab share), the host's "New agent" placeholder in the person's language, and null until the list has answered (N2: a
 * name is never guessed first and replaced). */
export function useAgentTitle(workspaceId: string): string | null {
  const revision = useApiAuthRevision();
  const t = useText();
  const host = useHostText();
  const agents = useQuery({ queryKey: ['agent-home', revision], queryFn: ({ signal }) => homeClient.read(signal), retry: false });
  const listed = agents.data?.agents.find(agent => agent.workspace_id === workspaceId)?.name;
  return agents.isPending ? null : host.phrase(listed ?? t('blueprint.title'));
}
