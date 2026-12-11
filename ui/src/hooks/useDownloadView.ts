import { useQuery } from '@tanstack/react-query';
import { readDownload } from '../api/downloadClient';
import { useApiAuthRevision } from './useApiAuthRevision';
import { useAuth } from './useAuth';

/** The "Run it yourself" read, one query for every place that shows it (Settings' block, its import card, the Conversations tab).
 * `configured` is the server's own switch: false means this server does not offer the download, and nothing about it is shown as on.
 * The download is the account owner's: for a team builder nothing is asked (the host would answer 403 `owner_only`) and there is no data. */
export function useDownloadView(workspaceId: string) {
  const revision = useApiAuthRevision();
  const { loaded, builder } = useAuth();
  return useQuery({
    // asked once the session is known: before that a builder is not yet told apart from the owner
    queryKey: ['download', revision, workspaceId], retry: false, enabled: loaded && !builder,
    queryFn: ({ signal }) => readDownload(workspaceId, signal),
    // While the server is building, asked again every 5 s (a build takes minutes); otherwise once.
    refetchInterval: current => (current.state.data?.status === 'building' ? 5000 : false),
  });
}
