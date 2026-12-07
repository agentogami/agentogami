import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { createBrowserRouter, RouterProvider } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { SpecReviewCard } from '../src/components/SpecReviewCard';
import { LivePanel } from '../src/components/LivePanel';
import { DownloadPanel } from '../src/components/DownloadPanel';
import { KernelApprovalCard } from '../src/components/KernelApprovalCard';
import type { PendingApprovalView } from '../src/api/generated';
import { KnowledgeCard } from '../src/components/KnowledgeCard';
import { PageChoiceCard } from '../src/components/PageChoiceCard';
import type { PageChoice } from '../src/api/generated';
import { Inbox } from '../src/screens/Inbox';
import { TrySampleData } from '../src/components/TrySampleData';
import { ImprovementPanel } from '../src/components/ImprovementPanel';
import { Blueprint, useBlueprint } from '../src/components/Blueprint';
import { LanguageProvider } from '../src/i18n';
import { PastedKeyCard } from '../src/components/PastedKeyCard';
import { pastedKeysIn, showPastedKeys } from '../src/api/credentialClient';
import { isolate } from '../src/components/hostPhrases';
import { useText } from '../src/i18n';
import { Card } from '../src/components/ui/primitives';
import '../src/index.css';

function BlueprintCard() {
  const query = useBlueprint('ws1', '');
  return <Blueprint data={query.data} loading={query.isFetching} error={query.isError} refresh={() => { void query.refetch(); }}
    working={false} workspaceId="ws1" />;
}

/** The approval card as the approvals read feeds it: a read counts, and a test may set `nextApproval` (the same approval at its
 * next revision) to be what that read returns, so the card is replaced the way the real one is. */
function ApprovalFixture() {
  const [approval, setApproval] = useState(() => JSON.parse(new URLSearchParams(location.search).get('approval') ?? '{}') as PendingApprovalView);
  return <KernelApprovalCard approval={approval} onRefresh={() => {
    const w = window as unknown as { approvalRefreshes?: number; nextApproval?: PendingApprovalView };
    w.approvalRefreshes = (w.approvalRefreshes ?? 0) + 1;
    if (w.nextApproval) setApproval(w.nextApproval);
  }} />;
}

/** the person's message as the host kept it (a reference where each pasted key was) and the card under it for each key. */
function PastedKeyFixture() {
  const w = window as unknown as { keptMessage?: string; keyNeeds?: { service: string; ref: string; kind: 'http'; scope: string }[] };
  const t = useText();
  const text = w.keptMessage ?? '';
  return <div className="studio-pane flex flex-col gap-3 p-4">
    <Card className="studio-msg studio-msg--you" aria-label="Your message"><p className="studio-who">You</p>
      <p dir="auto">{showPastedKeys(text, label => isolate(t('pastedKey.inline', { label: isolate(label) })))}</p></Card>
    {pastedKeysIn(text).map(found => <PastedKeyCard key={found.ref} label={found.label} pastedRef={found.ref} needs={w.keyNeeds ?? []} />)}
  </div>;
}

/** 05.37/05.38 cards on their own: the spec says which card (`?card=`), the workspace is fixed. */
function Fixture() {
  const card = new URLSearchParams(location.search).get('card');
  return <main>
    {card === 'review' && <SpecReviewCard workspaceId="ws1" onAsk={text => { (window as unknown as { asked?: string }).asked = text; }} />}
    {card === 'live' && <LivePanel workspaceId="ws1" onAsk={text => { (window as unknown as { asked?: string }).asked = text; }} />}
    {card === 'download' && <DownloadPanel workspaceId="ws1" />}
    {card === 'pagechoice' && <PageChoiceCard workspaceId="ws1" choice={(window as unknown as { choiceFixture: PageChoice }).choiceFixture} handOff={async text => {
      const w = window as unknown as { handOffs?: string[]; refuseHandOff?: boolean };
      (w.handOffs ??= []).push(text);
      if (w.refuseHandOff) throw new Error('Your designer is busy. Try again when it has finished.');
      return 'run-2';
    }} />}
    {card === 'knowledge' && <KnowledgeCard workspaceId="ws1" sessionId="brain:ws1" canHandOff={() => !(window as unknown as { designerBusy?: boolean }).designerBusy} handOff={async text => {
      const w = window as unknown as { handOffs?: string[]; refuseHandOff?: boolean };
      (w.handOffs ??= []).push(text);
      if (w.refuseHandOff) throw new Error('Your designer is busy. Try again when it has finished.');
      return 'run-2';
    }} />}
    {card === 'approval' && <ApprovalFixture />}
    {card === 'inbox' && <Inbox />}
    {card === 'buildflow' && <><ApprovalFixture /><BlueprintCard /><SpecReviewCard workspaceId="ws1" /></>}
    {card === 'blueprint' && <BlueprintCard />}
    {card === 'sample' && <TrySampleData workspaceId="ws1" onAsk={text => { (window as unknown as { asked?: string[] }).asked = [...((window as unknown as { asked?: string[] }).asked ?? []), text]; }} />}
    {card === 'pastedkey' && <PastedKeyFixture />}
    {card === 'improve' && <ImprovementPanel workspaceId="ws1" onAsk={text => { (window as unknown as { asked?: string[] }).asked = [...((window as unknown as { asked?: string[] }).asked ?? []), text]; }} />}
    <label>Conversation<textarea aria-label="Conversation" /></label>
  </main>;
}
const router = createBrowserRouter([{ path: '*', element: <Fixture /> }]);
// `?lang=fa` shows the cards in Persian, right to left (05.57); without it they stand outside a language provider, as before.
const language = new URLSearchParams(location.search).get('lang');
const app = <QueryClientProvider client={new QueryClient({ defaultOptions: {
  queries: { retry: false }, mutations: { retry: false } } })}><RouterProvider router={router} /></QueryClientProvider>;
createRoot(document.getElementById('root')!).render(language ? <LanguageProvider initial={language}>{app}</LanguageProvider> : app);
