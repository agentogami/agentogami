import { useQuery } from '@tanstack/react-query';
import { requestJson } from '../api/client';
import { readReview } from '../api/designerFlowClient';
import { homeClient } from '../api/homeClient';
import type { CurrentSpec } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import type { MessageKey } from '../i18n';

/** M7 (e2e lane B, 05.24): Simple view never shows a raw workspace id or a version hash. A version is "Version N", the agent
 * is its name; Advanced may show a short hash. The host sends a version as its content hash, and the number only for the
 * live design, so the words below say what the page can prove and nothing more. */
export const isRawHash = (value: string): boolean => /^(?:sha256:)?[0-9a-f]{24,}$/i.test(value);
export const isRawWorkspaceId = (value: string): boolean => /^ws_[0-9a-f]{12}$/.test(value);
export const shortHash = (value: string): string => value.replace(/^sha256:/i, '').slice(0, 12);

export type CurrentBuild = {
  /** The agent's own name from the Agents list, or null while it is unknown. */
  name: string | null;
  /** The content hash of the design under review (the review card's spec), the number of the live design, or null. */
  hash: string | null; number: number | null;
  /** The number is not answered yet: a page then says no version sentence (a loading line), never one it has to change. */
  pending: boolean;
};

/** What the page knows about the build it is talking about. The reads share their cache keys with the Studio's review card,
 * the Versions tab and Agents Home, so asking again costs nothing. A read that fails leaves its part null. */
export function useCurrentBuild(workspaceId: string): CurrentBuild {
  const revision = useApiAuthRevision();
  const review = useQuery({ queryKey: ['designer-review', revision, workspaceId], retry: false,
    queryFn: ({ signal }) => readReview(workspaceId, signal) });
  // The number belongs to the design under review: when a newer version is built (a new hash), it is read again, so the cards beside
  // the header never keep the number of the version before. (Invalidating `['spec-current', id]` still reaches it: a key prefix.)
  // Read once the review has said which design that is (or cannot), never first for "none known yet" and then again.
  const current = useQuery({ queryKey: ['spec-current', workspaceId, review.data?.spec?.spec_hash ?? null], retry: false, enabled: !review.isPending,
    queryFn: ({ signal }) => requestJson<CurrentSpec>(`/api/workspaces/${encodeURIComponent(workspaceId)}/spec/current`, { signal }) });
  const agents = useQuery({ queryKey: ['agent-home', revision], retry: false, queryFn: ({ signal }) => homeClient.read(signal) });
  return {
    name: agents.data?.agents.find(agent => agent.workspace_id === workspaceId)?.name ?? null,
    hash: review.data?.spec?.version ?? null,
    number: typeof current.data?.version === 'number' ? current.data.version : null,
    pending: review.isPending || current.isPending,
  };
}

type Say = (key: MessageKey, vars?: Record<string, string | number>) => string;

/** The agent's name for a person: a raw workspace id is replaced by the name from the Agents list, or "Your agent". */
export function agentName(raw: string, build: CurrentBuild, t: Say): string {
  return isRawWorkspaceId(raw) ? build.name ?? t('blueprint.title') : raw;
}

/** One version for a person. A label that is not a hash ("v2") is shown as it came. */
export function versionWords(value: string, build: CurrentBuild, advanced: boolean, t: Say): string {
  if (!isRawHash(value)) return value;
  if (advanced) return shortHash(value);
  if (build.hash !== null && build.hash === value) return build.number !== null ? t('version.number', { n: build.number }) : t('version.current');
  return build.hash === null ? t('version.thisOne') : t('version.earlier');
}

