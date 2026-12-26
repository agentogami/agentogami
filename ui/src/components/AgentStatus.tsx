import { useQuery } from '@tanstack/react-query';
import { readReview } from '../api/designerFlowClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { versionNumber } from '../api/goLiveClient';
import { homeClient } from '../api/homeClient';
import { useNumber } from './hostPhrases';
import { useLiveView } from './LivePanel';
import { useCurrentBuild } from './versionName';
import { useText } from '../i18n';
import { Badge } from './ui/primitives';
import { builtBadge, builtState, type BuiltState } from './builtState';
import { useDesignerWorking } from './StatusStrip';
import './AgentStatus.css';

/** The two facts the Agent page header and the Where-it-works tab share: which version is live, and whether a newer one waits.
 * Every value comes from reads the page already makes (the review, the live view, the current design); nothing is guessed:
 * a version number that the host did not give is left out and the words say "Live" or "Newer version" without it. */
export type AgentStatus = {
  /** The live view says a version is being served. */
  live: boolean;
  /** The number of the live version, when the page can prove it. */
  liveNumber: number | null;
  /** A version other than the live one exists: still being built, or built (usable now, with its test or the designer's improvement
   * in work as information; owner, 2026-11-27). */
  pending: null | { number: number | null; state: 'building' | BuiltState;
    /** `building` only: the host has a build of this agent running now. Otherwise the design is waiting for the person. */
    working?: boolean };
  /** Something has been designed at all (a spec or phases): "Not live yet" is only said of an agent that exists. */
  started: boolean;
};

export function useAgentStatus(workspaceId: string): AgentStatus {
  const revision = useApiAuthRevision();
  const review = useQuery({ queryKey: ['designer-review', revision, workspaceId], retry: false,
    queryFn: ({ signal }) => readReview(workspaceId, signal) });
  const card = review.data;
  const spec = card?.spec ?? null;
  const live = useLiveView(workspaceId, spec !== null).data;
  const build = useCurrentBuild(workspaceId);
  const agents = useQuery({ queryKey: ['agent-home', revision], retry: false, queryFn: ({ signal }) => homeClient.read(signal) });
  const designerWorking = useDesignerWorking(workspaceId);
  const working = agents.data?.agents.find(agent => agent.workspace_id === workspaceId)?.status === 'building';
  // the same fact Home shows: served on a stand-in model gateway (`local`) is a test, not live; and (review F2) an earlier
  // version the person put live that the server still serves while the committed build is on its way keeps the agent live.
  const servedNow = live?.status === 'live' && !live.local;
  const still = !servedNow ? (live?.again ? live.version : live?.still_serving) ?? null : null;
  const isLive = servedNow || still !== null;
  const liveNumber = !isLive ? null : versionNumber(servedNow ? live?.version : still) ?? (servedNow && live?.current ? build.number : null);
  const started = spec !== null || (card?.phases.length ?? 0) > 0;
  // Go live was clicked for this exact version (or the server is starting it): it is no longer only built, it is on its way.
  const goingLive = card?.deliver.clicked === true || live?.status === 'starting' || live?.status === 'waiting';
  const newer = isLive ? !((servedNow || live?.again) && live?.current) : started;
  const pending = !newer || !card || goingLive ? null
    : { number: build.number !== null && build.number !== liveNumber ? build.number : null,
      state: spec !== null ? builtState(card, designerWorking) : 'building' as const, working };
  return { live: isLive, liveNumber, pending, started };
}

/** The header's status badges: "Version N live" (mint, only while live) and, when a newer version exists, "Being built" (iris) or one
 * of the built family: "Built", "Built · being tested", "Built · improving" (with "Version M" when the page can prove the number). The
 * test's result never reads as a condition: a built agent can go live. An agent not live yet says so in neutral words. */
export function AgentStatusBadges({ workspaceId }: { workspaceId: string }) {
  const t = useText();
  const num = useNumber();
  const status = useAgentStatus(workspaceId);
  if (!status.started && !status.live) return null;
  const next = status.pending;
  const built = next && next.state !== 'building' ? builtBadge(next.state, next.number !== null) : null;
  const pending = !next ? null : built ? { tone: built.tone, text: t(built.key, { n: num(next.number ?? 0) }) }
    : next?.working ? { tone: 'ai' as const, text: t('agent.status.building') } : { tone: 'neutral' as const, text: t('agent.status.waiting') };
  return <div className="agent-status" role="group" aria-label="Agent status">
    {status.live ? <Badge mark tone="success">{status.liveNumber !== null ? t('agent.status.live', { n: num(status.liveNumber) }) : t('agent.status.liveBare')}</Badge>
      : <Badge>{t('agent.status.notLive')}</Badge>}
    {pending && <Badge mark tone={pending.tone}>{pending.text}</Badge>}
  </div>;
}
