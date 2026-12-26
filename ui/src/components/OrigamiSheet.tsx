import { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { BookOpen, Cable, Flag, FlaskConical, MessageCircle, PanelRightClose, SlidersHorizontal } from 'lucide-react';
import { readStarters } from '../api/qualityClient';
import { useHeaderTest } from '../hooks/useHeaderTest';
import { useTestBefore } from '../hooks/useTestBefore';
import { useQualityView } from './SelfTestState';
import { gradedCounts } from './gradedCounts';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { AdvancedScope, useText } from '../i18n';
import { RunConsole } from '../screens/RunConsole';
import { KnowledgeCard } from './KnowledgeCard';
import { SelfTestNotice } from './SelfTestNotice';
import { GoLiveCard } from './cards/GoLiveCard';
import { DraftCard, NeedsSide, SourcesCard } from './cards/SmallCards';
import { TestReportCard } from './cards/TestReportCard';
import { WeeklyCard } from './cards/WeeklyCard';
import { useNumber } from './hostPhrases';
import { OpsDocs } from './ops/OpsDocs';
import { Button, IconTile, Loader } from './ui/primitives';
import { useCurrentBuild } from './versionName';
import './OrigamiSheet.css';

export type SheetTab = 'try' | 'tests' | 'knowledge';

export function OrigamiSheet({
  hidden = false,
  workspaceId,
  sessionId,
  tab,
  onTabChange,
  onFold,
  built,
  builtKnown,
  testCounts = null,
  tryCard,
  focusTryTick,
  onOpenTryClick,
  keyCards,
  handOffReady,
  onHandOff,
  canHandOff,
  latestRunId,
  reporting,
  reportedTest,
  returnedAt,
  selfTestIdle,
  onContinueSelfTest,
  onAskFix,
  onStageFiles,
}: {
  hidden?: boolean;
  workspaceId: string;
  sessionId: string;
  tab: SheetTab;
  onTabChange: (tab: SheetTab) => void;
  onFold: () => void;
  built: boolean;
  /** False until the host has said whether a version is built: then nothing is said of it. */
  builtKnown: boolean;
  testCounts?: { passed: number | null; of: number | null } | null;
  tryCard: boolean;
  focusTryTick: number;
  onOpenTryClick: () => void;
  keyCards: ReadonlySet<string>;
  handOffReady: boolean;
  onHandOff: (input: string, platformText?: string) => Promise<string>;
  canHandOff: () => boolean;
  latestRunId: string;
  reporting: boolean;
  reportedTest: string;
  returnedAt: string | null;
  selfTestIdle: boolean;
  onContinueSelfTest: () => Promise<boolean>;
  onAskFix: (note: string) => void;
  onStageFiles?: (files: File[]) => void;
}) {
  const t = useText();
  const num = useNumber();
  const revision = useApiAuthRevision();
  const [search] = useSearchParams();
  const build = useCurrentBuild(workspaceId);
  const trySurface = useRef<HTMLElement>(null);
  const [tryMounted, setTryMounted] = useState(tab === 'try');
  const [dropping, setDropping] = useState(false);
  useEffect(() => { if (tab === 'try') setTryMounted(true); }, [tab]);
  const starters = useQuery({
    queryKey: ['quality-starters', revision, workspaceId],
    retry: false,
    enabled: (tab === 'try' || tryMounted) && built,
    queryFn: ({ signal }) => readStarters(workspaceId, signal),
  });

  useEffect(() => {
    if (!focusTryTick || tab !== 'try') return;
    let frames = 0, frame = 0;
    const focusInput = () => {
      const box = trySurface.current?.querySelector<HTMLTextAreaElement>('textarea');
      if (!box && ++frames < 60) { frame = requestAnimationFrame(focusInput); return; }
      box?.focus({ preventScroll: true });
    };
    frame = requestAnimationFrame(focusInput);
    return () => cancelAnimationFrame(frame);
  }, [focusTryTick, tab]);

  const tryPage = `/workspaces/${encodeURIComponent(workspaceId)}/agent/try${search.get('try_run') ? `?try_run=${encodeURIComponent(search.get('try_run')!)}` : ''}`;
  // while a newer test runs, the tab keeps the last finished count, marked as the test before's
  const testing = useHeaderTest(workspaceId).open;
  const quality = useQualityView(workspaceId, testing);
  const { before } = useTestBefore(workspaceId, quality.data && (quality.data.report?.evaluation_id ?? null));
  const last = before ? quality.data?.report : null;
  const count = last ? { passed: last.totals.passed, of: gradedCounts(last.totals.passed, last.totals.of, last.totals.failed, last.untested?.length ?? 0).graded } : testCounts;
  const showTestCount = count != null && count.passed !== null && count.of !== null && count.of > 0;

  return <aside
    id="origami-sheet"
    hidden={hidden}
    data-dropping={dropping ? 'true' : undefined}
    className="origami-sheet origami-crease-surface"
    aria-label={t('sheet.region')}
    onDragOver={event => {
      if (!onStageFiles || !event.dataTransfer.types.includes('Files')) return;
      event.preventDefault();
      if (!dropping) setDropping(true);
    }}
    onDragLeave={event => {
      if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDropping(false);
    }}
    onDrop={event => {
      if (!onStageFiles || !event.dataTransfer.files.length) return;
      event.preventDefault();
      setDropping(false);
      onStageFiles(Array.from(event.dataTransfer.files));
    }}
  >
    <header className="origami-sheet-bar">
      <div role="tablist" aria-label={t('sheet.tabs')} className="origami-sheet-tabs">
        {tryCard && <button type="button" role="tab" aria-selected={tab === 'try'} className="origami-sheet-tab" onClick={() => onTabChange('try')}>
          <MessageCircle aria-hidden="true" />{t('sheet.tab.try')}
          {built && <span className="live-dot" aria-hidden="true" />}
        </button>}
        <button type="button" role="tab" aria-selected={tab === 'tests'} className="origami-sheet-tab" onClick={() => onTabChange('tests')}>
          <FlaskConical aria-hidden="true" />{t('sheet.tab.tests')}
          {showTestCount && <span className="origami-tab-count" data-before={last ? 'true' : undefined} title={last ? t('quality.testBefore') : undefined}>{num(count.passed!)}/{num(count.of!)}</span>}
        </button>
        <button type="button" role="tab" aria-selected={tab === 'knowledge'} className="origami-sheet-tab" onClick={() => onTabChange('knowledge')}>
          <BookOpen aria-hidden="true" />{t('sheet.tab.knowledge')}
        </button>
      </div>
      <Button variant="quiet" onClick={onFold}><PanelRightClose aria-hidden="true" />{t('sheet.fold')}</Button>
    </header>

    {(tab === 'try' || tryMounted) && (built && tryCard
      ? <section ref={trySurface} hidden={tab !== 'try'} className="origami-try-surface" aria-label="Try it">
        <div className="origami-try-bar">
          {build.pending ? <Loader /> : <span>{build.number !== null ? t('card.try.metaN', { n: num(build.number) }) : t('card.try.meta')}</span>}
          <div className="origami-try-actions">
            <Button variant="quiet" onClick={() => onAskFix(t('sheet.flagTeachPrompt'))}><Flag aria-hidden="true" />{t('sheet.flagTeach')}</Button>
            <Link className="ui-button ui-button--quiet" to={tryPage}>{t('card.try.page')}</Link>
          </div>
        </div>
        <div className="origami-try-console"><RunConsole embedded starters={starters.data?.questions} /></div>
      </section>
      : tab === 'try' ? <div className="origami-sheet-scroll"><div className="origami-paper">{builtKnown ? <p className="ui-secondary">{t('sheet.tryNotBuilt')}</p> : <Loader />}</div></div> : null)}

    {tab === 'tests' && <div className="origami-sheet-scroll">
      <GoLiveCard workspaceId={workspaceId} onAskTest={onAskFix} />
      {tryCard && built && <section data-card="try" className="talk-card" aria-label="Try it">
        <header><IconTile icon={MessageCircle} /><div><h3>{t('card.try.title')}</h3>
          {build.pending ? <Loader /> : <p className="talk-card-meta">{build.number !== null ? t('card.try.metaN', { n: num(build.number) }) : t('card.try.meta')}</p>}</div></header>
        <div className="talk-card-actions">
          <Button onClick={onOpenTryClick}>{t('card.try.open')}</Button>
          <Link className="ui-button ui-button--quiet" to={tryPage}>{t('card.try.page')}</Link>
        </div>
      </section>}
      <DraftCard workspaceId={workspaceId} ready={handOffReady} onAsk={async request => { await onHandOff(request); }} />
      <TestReportCard workspaceId={workspaceId} onAskFix={onAskFix} />
      <SelfTestNotice workspaceId={workspaceId} latestRunId={latestRunId} reporting={reporting} reported={reportedTest} returnedAt={returnedAt} idle={selfTestIdle} onContinue={onContinueSelfTest} />
      <WeeklyCard workspaceId={workspaceId} />
      <SourcesCard workspaceId={workspaceId} keyCards={keyCards} />
      <div className="origami-paper">
        <NeedsSide workspaceId={workspaceId} />
      </div>
      {/* the chat page, the website widget, the API and MCP are the agent page's Use your agent tab (Go live is the page header's) */}
      {built && <div className="origami-sheet-foot">
        <Link className="ui-button ui-button--quiet" to={`/workspaces/${encodeURIComponent(workspaceId)}/agent/use`}>
          <Cable aria-hidden="true" />{t('sheet.connect.open')}
        </Link>
      </div>}
    </div>}

    {tab === 'knowledge' && <div className="origami-sheet-scroll">
      <KnowledgeCard workspaceId={workspaceId} sessionId={sessionId} handOff={onHandOff} canHandOff={canHandOff} onStageToBrain={onStageFiles} showReads={false} />
      <SourcesCard workspaceId={workspaceId} keyCards={keyCards} />
      <div className="origami-paper"><AdvancedScope className="agent-advanced-tab"><OpsDocs wsId={workspaceId} /></AdvancedScope></div>
      <div className="origami-sheet-foot">
        <Link className="ui-button ui-button--secondary" to={`/workspaces/${encodeURIComponent(workspaceId)}/agent/advanced/build`}>
          <SlidersHorizontal aria-hidden="true" />{t('sheet.openAdvanced')}
        </Link>
      </div>
    </div>}
  </aside>;
}
