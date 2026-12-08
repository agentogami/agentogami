import { createRoot } from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { BackgroundTasks } from '../src/components/BackgroundTasks';
import { LanguageProvider } from '../src/i18n';
import '../src/index.css';

// the background-task section on its own, in the person's saved language (the real provider and setting), so a refusal's
// code can be seen turned into Studio's own words.
createRoot(document.getElementById('root')!).render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })}>
  <LanguageProvider><BackgroundTasks authRevision={0} /></LanguageProvider></QueryClientProvider>);
