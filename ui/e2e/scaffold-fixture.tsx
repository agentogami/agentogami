import { createRoot } from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { OpsTools } from '../src/components/ops/OpsTools';
import '../src/index.css';

createRoot(document.getElementById('root')!).render(<QueryClientProvider client={new QueryClient({
  defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
})}><MemoryRouter><main><OpsTools wsId="ws_111111111111" /></main></MemoryRouter></QueryClientProvider>);
