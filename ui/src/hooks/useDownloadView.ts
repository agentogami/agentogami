import { useQuery } from '@tanstack/react-query';
import { readDownload } from '../api/downloadClient';
import { useApiAuthRevision } from './useApiAuthRevision';

/** The "Run it yourself" read, one query for every place that shows it (Settings' block, its import card, the Conversations tab).
 * `configured` is the server's own switch: false means this server does not offer the download, and nothing about it is shown as on. */
export function useDownloadView(workspaceId: string) {
  const revision = useApiAuthRevision();
  return useQuery({
    queryKey: ['download', revision, workspaceId], retry: false,
    queryFn: ({ signal }) => readDownload(workspaceId, signal),
    // While the server is building, asked again every 5 s (a build takes minutes); otherwise once.
    refetchInterval: current => (current.state.data?.status === 'building' ? 5000 : false),
  });
}
