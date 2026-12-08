import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { createMemoryRouter, RouterProvider, useParams } from 'react-router-dom';
import { QueryClient, QueryClientProvider, useIsFetching } from '@tanstack/react-query';
import { StreamingMarkdown } from '../src/components/ui/StreamingMarkdown';
import { RunConsole } from '../src/screens/RunConsole';
import { Studio } from '../src/screens/Studio';
import { AdminConsole } from '../src/screens/AdminConsole';
import { CompositionReport } from '../src/components/CompositionReport';
import { LanguageProvider } from '../src/i18n';
import '../src/index.css';

function MarkdownFixture() {
  const [text, setText] = useState('Start **hel');
  return <main className="p-4"><label>Accumulated text<textarea value={text} onChange={event => setText(event.target.value)} /></label>
    <article aria-label="Markdown message"><StreamingMarkdown text={text} /></article></main>;
}
/** the Composition check is no longer a step of the flow. The component stays in the code (its host routes too),
 * so it is mounted on its own here and its own tests keep running. */
function CompositionFixture() { return <CompositionReport workspaceId={useParams().id ?? ''} />; }
const path = new URLSearchParams(location.search).get('path') || '/';
function RemountStudioFixture() {
  const [visible, setVisible] = useState(true);
  const reads = useIsFetching({ queryKey: ['session-mode'] });
  return <><button onClick={() => setVisible(value => !value)}>{visible ? 'Hide Studio' : 'Show Studio'}</button>
    <output aria-label="Pending mode reads">{reads}</output>
    {visible && <Studio />}</>;
}
const router = createMemoryRouter([
  { path: '/', element: <MarkdownFixture /> },
  { path: '/agents/:id', element: <RunConsole /> },
  { path: '/workspaces/:id/try', element: <RunConsole /> },
  { path: '/workspaces/:id/studio', element: <Studio /> },
  { path: '/workspaces/:id/composition', element: <CompositionFixture /> },
  { path: '/workspaces/:id/studio-remount', element: <RemountStudioFixture /> },
  { path: '/admin', element: <AdminConsole /> },
], { initialEntries: [path] });
createRoot(document.getElementById('root')!).render(<QueryClientProvider client={new QueryClient({ defaultOptions: {
  queries: { retry: false }, mutations: { retry: false },
} })}><LanguageProvider><RouterProvider router={router} /></LanguageProvider></QueryClientProvider>);   // a spec may set Persian
