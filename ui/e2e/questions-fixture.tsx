import { createRoot } from 'react-dom/client';
import { createBrowserRouter, RouterProvider, useSearchParams } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { QuestionRun } from '../src/components/QuestionRun';
import '../src/index.css';

function QuestionFixture() {
  const [search] = useSearchParams();
  const runId = search.get('run') || '';
  return <QuestionRun key={runId} initialRunId={runId} embedded={search.get('embedded') === '1'} />;
}

const router = createBrowserRouter([{ path: '*', element: <QuestionFixture /> }]);
createRoot(document.getElementById('root')!).render(<QueryClientProvider client={new QueryClient({ defaultOptions: {
  queries: { retry: false }, mutations: { retry: false },
} })}><RouterProvider router={router} /></QueryClientProvider>);
