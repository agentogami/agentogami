import { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { MessageCircle } from 'lucide-react';
import { kernelRunClient } from '../../api/kernelRunClient';
import { readReview } from '../../api/designerFlowClient';
import { readStarters } from '../../api/qualityClient';
import { recallSending } from '../../api/sentMemory';
import { useApiAuthRevision } from '../../hooks/useApiAuthRevision';
import { useText } from '../../i18n';
import { RunConsole } from '../../screens/RunConsole';
import { useNumber } from '../hostPhrases';
import { reviewInterval } from '../StatusStrip';
import { useCurrentBuild } from '../versionName';
import { Button, IconTile, Loader } from '../ui/primitives';
import './cards.css';

/** Studio redesign slice 4: try the built version where the designer said "try it", inside the conversation (UXR "Trying the agent"; W1).
 * The card is shown once a version is built, folded to one line; "Try it here" opens the agent's own console in place (the same
 * RunConsole as the Try tab, its own `try_run` cursor beside the designer's `brain_run`, never mixed). It opens by itself when a try is on
 * screen (`try_run` in the address) or a question is still on its way after a reload ('s kept send, L1 and L2), so the question is
 * shown and sent again with its own request key, never as a second run. The made-up shop of "Try on sample data" is not offered here
 * (proof round 1: it showed a shop's orders to agents that have nothing to do with a shop); the Try page keeps it. No gate: a thumb or a flag on an answer is a feedback row. Before a build there is no card.
 * "Open on its own page" goes to the try console's own page, with the try on screen, for a long try with the whole window. */
export function TryCard({ workspaceId }: { workspaceId: string }) {
  const t = useText();
  const num = useNumber();
  const revision = useApiAuthRevision();
  const [search] = useSearchParams();
  const review = useQuery({ queryKey: ['designer-review', revision, workspaceId], retry: false, queryFn: ({ signal }) => readReview(workspaceId, signal),
    refetchInterval: current => reviewInterval(current.state.data) });
  // Read again whenever the designer's review names a new version, so the card appears when a build is saved (the review is what polls).
  const workspace = useQuery({ queryKey: ['native-run-workspace', revision, workspaceId, review.data?.spec?.spec_hash ?? null], retry: false,
    queryFn: ({ signal }) => kernelRunClient.workspace(workspaceId, signal) });
  const build = useCurrentBuild(workspaceId);
  const resuming = Boolean(search.get('try_run')) || recallSending(workspaceId) !== null;
  const [open, setOpen] = useState(resuming);
  useEffect(() => { if (resuming) setOpen(true); }, [resuming]);
  // Proof round 1, bug 7: the person's "Try it here" brings the agent's own box into view and puts the cursor in it, so the box they
  // type in next is the one that talks to the agent (the designer's box below says whom it talks to). Only on their click, not on a
  // reload that reopens a try.
  const card = useRef<HTMLElement>(null);
  const [opened, setOpened] = useState(0);
  useEffect(() => {
    if (!opened) return;
    let frames = 0, frame = 0;
    const find = () => {
      const box = card.current?.querySelector<HTMLTextAreaElement>('textarea');
      if (!box && ++frames < 60) { frame = requestAnimationFrame(find); return; }
      if (!box) return;
      box.scrollIntoView({ block: 'center', behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
      box.focus({ preventScroll: true });
    };
    frame = requestAnimationFrame(find);
    return () => cancelAnimationFrame(frame);
  }, [opened]);
  const starters = useQuery({ queryKey: ['quality-starters', revision, workspaceId], retry: false, enabled: open,
    queryFn: ({ signal }) => readStarters(workspaceId, signal) });
  const page = `/workspaces/${encodeURIComponent(workspaceId)}/agent/try${search.get('try_run') ? `?try_run=${encodeURIComponent(search.get('try_run')!)}` : ''}`;
  // Built is the engine's record of a saved agent (the workspace's client agent), the same fact the try console runs on (invariant 2).
  const built = typeof workspace.data?.client_agent_id === 'string' && workspace.data.client_agent_id.trim() !== '';
  if (!built) return null;
  return <section ref={card} className="talk-card" aria-label="Try it">
    <header><IconTile icon={MessageCircle} /><div><h3>{t('card.try.title')}</h3>
      {build.pending ? <Loader /> : <p className="talk-card-meta">{build.number !== null ? t('card.try.metaN', { n: num(build.number) }) : t('card.try.meta')}</p>}</div></header>
    {open ? <>
      <div className="try-card-console"><RunConsole embedded starters={starters.data?.questions} /></div>
      <div className="talk-card-actions"><Button variant="quiet" onClick={() => setOpen(false)}>{t('card.try.close')}</Button>
        <Link className="ui-button ui-button--quiet" to={page}>{t('card.try.page')}</Link></div>
    </> : <div className="talk-card-actions"><Button onClick={() => { setOpen(true); setOpened(value => value + 1); }}>{t('card.try.open')}</Button>
      <Link className="ui-button ui-button--quiet" to={page}>{t('card.try.page')}</Link></div>}
  </section>;
}
