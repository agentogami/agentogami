import { Link } from 'react-router-dom';
import { ArrowRight } from 'lucide-react';
import { Button, Card, ErrorState } from '../components/ui/primitives';
import { useText } from '../i18n';
import type { StartBuildCard } from '../api/designerClient';
import { talkPath, type StartBuild } from './useStartBuild';
import './BrainActionCards.css';

// BF.7, start_build only (brain-first-studio §3.3), Studio redesign slice 7: the brain's card at Home. The label
// is plain text (`dir="auto"`, no markup, no link built from it). Rendering it makes no request. Its button is the one creator of an
// agent in Studio: the person's click creates the agent, sends the card's brief as their first message in its conversation and opens
// Talk (`useStartBuild`). A card that already made its agent in this browser opens that agent instead. A card of any other kind renders
// nothing. Teal = the action (the card's one main action); the card itself is the brain's message surface (iris), as the words above it.

/** What went wrong (or is missing) in the start of the card `cardKey`, in words, where its button stands. */
export function StartProblem({ cardKey, build, onAttach }: { cardKey: string; build: StartBuild; onAttach: () => void }) {
  const t = useText();
  const problem = build.problem?.key === cardKey ? build.problem : null;
  if (!problem) return null;
  const { kind, why = '', many } = problem;
  if (kind === 'create') return <ErrorState title={t('home.createUnknown.title')} description={t('home.createUnknown.text')} />;
  if (kind === 'start') return <ErrorState title={t('home.startUnknown.title')} description={t('homeChat.actions.startUnknown')}>
    <Button disabled={build.busyKey !== ''} onClick={build.retry}>{t('home.retry')}</Button></ErrorState>;
  if (kind === 'files' || kind === 'upload') return <ErrorState title={t('homeChat.actions.fileNotSent')}
    description={`${why} ${t(kind === 'upload' ? 'homeChat.actions.uploadAgain' : 'homeChat.actions.changeFile')}`} />;
  if (kind === 'missing') return <ErrorState title={t('homeChat.actions.fileGone')} description={t(many ? 'homeChat.actions.filesGoneText' : 'homeChat.actions.fileGoneText', { names: why })}>
    <Button onClick={onAttach}>{t('homeChat.actions.attachAgain')}</Button>
    <Button onClick={build.startWithout}>{t(many ? 'homeChat.actions.startWithoutMany' : 'homeChat.actions.startWithout')}</Button></ErrorState>;
  return kind === 'refused' ? <ErrorState title={t('home.refused.title')} description={t('home.refused.text')} /> : null;   // 'signin' is said at the top of Home
}

export function BrainActionCards({ cards, messageId, build, typed = '', carried, onAttach }: {
  cards: readonly { kind: string; label?: string; brief?: string }[]; messageId: string; build: StartBuild;
  /** What the person typed that the brain answered with this card: Talk shows it as their first message, the brief folded beside it. */
  typed?: string;
  /** The files that message was sent with. */
  carried?: readonly string[];
  onAttach: () => void;
}) {
  const t = useText();
  const shown = cards.filter((card): card is StartBuildCard => card.kind === 'start_build'
    && typeof card.label === 'string' && typeof card.brief === 'string');
  if (shown.length === 0) return null;
  return <Card className="brain-msg brain-msg--brain brain-actions" aria-label={t('homeChat.actions')}>
    {shown.map((card, index) => {
      const key = `${messageId}:${index}`;
      const made = build.started(key);
      const busy = build.busyKey === key;
      const problem = build.problem?.key === key ? build.problem.kind : null;
      return <div key={key} className="brain-action">
        {made && !busy && problem === null
          ? <Link className="ui-button ui-button--secondary brain-action__button" to={talkPath(made)}>
            <span dir="auto">{card.label}</span><ArrowRight aria-hidden="true" size={16} strokeWidth={1.75} className="brain-action__arrow" /></Link>
          : <Button variant="primary" className="brain-action__button" aria-busy={busy || undefined}
            disabled={build.busyKey !== '' || build.recovering} onClick={() => build.start(key, card.brief, typed, carried)}>
            <span dir="auto">{busy ? t('homeChat.actions.opening') : card.label}</span></Button>}
        <p className="brain-action__next ui-secondary">{made && !busy && problem === null ? t('homeChat.actions.made') : t('homeChat.actions.docs')}</p>
        <StartProblem cardKey={key} build={build} onAttach={onAttach} />
      </div>;
    })}
  </Card>;
}
