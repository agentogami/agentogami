import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiFixError } from '../api/client';
import { decideVersion, readVersion, startRound } from '../api/improvementClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { Badge, Button, Card } from './ui/primitives';
import { useText } from '../i18n';
import { useNumber } from './hostPhrases';
import { gradedCounts, restLine } from './gradedCounts';
import { withParts } from './ui/withParts';
import './SpecReviewCard.css';
import '../chat/bidi.css';

type Totals = { passed: number; of: number; failed?: number; could_not_run?: number };
const totalsOf = (card: unknown): Totals | null => {
  const value = (card as { totals?: Totals } | null)?.totals;
  return value && typeof value.passed === 'number' && typeof value.of === 'number' ? value : null;
};
const netOf = (card: unknown): number | null => {
  const value = (card as { comparison?: { net_passes?: number } | null } | null)?.comparison?.net_passes;
  return typeof value === 'number' ? value : null;
};

/** 04.99 (6),  Q9: one version the designer made, its changes with their reasons, and what its test said. The person
 * tries it, approves it or declines it. Approving is offered only when the host says this exact version meets every gate;
 * approving changes nothing that is live, and declining is always allowed. */
export function VersionCard({ workspaceId, task, candidateId, baseline, label, title = label, running = null, onRefused }: {
  workspaceId: string; task: string; candidateId: string; baseline: string;
  /** The card's English name: its accessible name, which stays the same in every language. */
  label: string;
  /** What the card is called on the page (the person's language); the same as `label` when not given. */
  title?: string;
  /** The panel's sentence for work the engine recorded as running, or null. A start refused as `already_running` says exactly it. */
  running?: string | null;
  /** Called when a start is refused as already running, so the panel reads the fact again. */
  onRefused?: () => void;
}) {
  const t = useText();
  const num = useNumber();
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const key = ['improvement-version', revision, workspaceId, candidateId] as const;
  const query = useQuery({ queryKey: key, retry: false,
    queryFn: ({ signal }) => readVersion(workspaceId, task, candidateId, baseline, signal) });
  const decide = useMutation({ mutationFn: (decision: 'confirm' | 'reject') =>
    decideVersion(workspaceId, task, candidateId, baseline, decision),
    onSuccess: next => cache.setQueryData(key, next), onError: () => void cache.invalidateQueries({ queryKey: key }) });
  const round = useMutation({ mutationFn: () => startRound(workspaceId, task, candidateId, baseline),
    onError: error => { if (error instanceof ApiFixError && error.code === 'already_running') onRefused?.(); },
    onSettled: () => void cache.invalidateQueries({ queryKey: key }) });
  const alreadyRunning = round.error instanceof ApiFixError && round.error.code === 'already_running';
  if (query.isError && query.error instanceof ApiFixError && [403, 404].includes(query.error.status)) return null;
  const review = query.data;
  if (!review) return query.isError ? <p role="alert">{t('versions.card.unreadable', { label: title })}</p> : null;
  const totals = totalsOf(review.card), net = netOf(review.card);
  const counts = totals && gradedCounts(totals.passed, totals.of, totals.failed, totals.could_not_run ?? 0);
  const rest = counts ? restLine(t, num, counts.notGraded, totals.could_not_run ?? 0) : '';
  const busy = decide.isPending || round.isPending;
  return <Card className="spec-review" aria-label={label}>
    <h5>{title} {review.approved ? <Badge mark tone="success">{t('versions.card.approved')}</Badge>
      : review.rejected ? <Badge>{t('versions.card.declined')}</Badge> : null}</h5>
    <ul aria-label={`${label} changes`}>{review.changes.map((change, index) => <li key={index}>
      {withParts(t('versions.card.change', { what: change.kind === 'instructions' ? t('versions.card.changeInstructions')
        : change.role ? t('versions.card.changeModel', { role: change.role }) : t('versions.card.changeModelBare') }),
      { reason: <span dir="auto" className="bidi-auto">{change.reason}</span> })}</li>)}</ul>
    {counts && counts.graded > 0 ? <p role="status">{t(net === null || net === 0 ? 'versions.card.tested' : net > 0 ? 'versions.card.testedMore' : 'versions.card.testedFewer',
      { passed: num(counts.passed), of: num(counts.graded), n: num(Math.abs(net ?? 0)) })}
      {rest && ` ${rest}.`}</p>
      : counts ? <p role="status">{rest}</p> : <p>{t('review.untested')}</p>}
    {review.why_not && !review.approved && !review.rejected && <p role="status" dir="auto" className="bidi-auto">{review.why_not}</p>}
    <div className="spec-review-actions">
      {!totals && <Button disabled={busy || running !== null} onClick={() => round.mutate()}>{t('versions.card.try')}</Button>}
      <Button disabled={busy || !review.approvable || review.approved} onClick={() => decide.mutate('confirm')}>{t('versions.card.approve')}</Button>
      <Button disabled={busy || review.rejected} onClick={() => decide.mutate('reject')}>{t('versions.card.reject')}</Button>
    </div>
    {alreadyRunning && <p role="alert">{running ?? t('quality.improve.running.improvementNoTime')}</p>}
    {(decide.isError || (round.isError && !alreadyRunning)) && <p role="alert">{t('versions.card.failed')}</p>}
  </Card>;
}
