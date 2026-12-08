import { useEffect, useState } from 'react';
import { MutationCache, QueryCache, QueryClient, QueryClientProvider, useQuery, useQueryClient } from '@tanstack/react-query';
import { createBrowserRouter, Navigate, RouterProvider } from 'react-router-dom';
import { LanguageProvider, useText } from '../i18n';
import { useTheme } from '../components/ui/theme';
import { ErrorState, Loader } from '../components/ui/primitives';
import { ApiError, owner } from './api';
import { Shell } from './Shell';
import { SignIn, Setup } from './screens/Access';
import { Overview } from './screens/Overview';
import { UsageScreen } from './screens/Usage';
import { ConversationsScreen } from './screens/Conversations';
import { ModelsScreen } from './screens/Models';
import { ToolsScreen } from './screens/Tools';
import { QualityScreen } from './screens/Quality';
import { FlagsScreen } from './screens/Flags';
import { KnowledgeScreen } from './screens/Knowledge';
import { ChannelsScreen } from './screens/Channels';
import { SystemScreen } from './screens/System';
import { SettingsScreen } from './screens/Settings';

// A session that ends (expired, signed out in another tab) turns any read into a 401: the gate reads the owner's state again
// and shows the sign-in, rather than every screen showing an error.
function signedOut(error: unknown, client: QueryClient) {
  if (error instanceof ApiError && error.status === 401) void client.invalidateQueries({ queryKey: ['owner-state'] });
}

const client: QueryClient = new QueryClient({
  queryCache: new QueryCache({ onError: error => signedOut(error, client) }),
  mutationCache: new MutationCache({ onError: error => signedOut(error, client) }),
  defaultOptions: { queries: { retry: (count, error) => !(error instanceof ApiError && error.status < 500) && count < 2,
    refetchOnWindowFocus: true, staleTime: 10_000 } },
});

const router = createBrowserRouter([{
  path: '/', element: <Shell />,
  children: [
    { index: true, element: <Overview /> },
    { path: 'conversations', element: <ConversationsScreen /> },
    { path: 'conversations/:handle', element: <ConversationsScreen /> },
    { path: 'usage', element: <UsageScreen /> },
    { path: 'models', element: <ModelsScreen /> },
    { path: 'tools', element: <ToolsScreen /> },
    { path: 'quality', element: <QualityScreen /> },
    { path: 'flags', element: <FlagsScreen /> },
    { path: 'knowledge', element: <KnowledgeScreen /> },
    { path: 'channels', element: <ChannelsScreen /> },
    { path: 'system', element: <SystemScreen /> },
    { path: 'settings', element: <SettingsScreen /> },
    { path: '*', element: <Navigate to="/" replace /> },
  ],
}], { basename: '/console' });

function Gate() {
  const t = useText();
  const queries = useQueryClient();
  const state = useQuery({ queryKey: ['owner-state'], queryFn: owner.state, staleTime: 60_000 });
  const [entered, setEntered] = useState(false);
  useEffect(() => { document.title = t('owner.title'); }, [t]);
  if (state.isPending) return <main className="oc-gate" aria-busy="true"><Loader /></main>;
  if (state.isError) {
    return <main className="oc-gate"><ErrorState title={t('owner.unreachable.title')} description={t('owner.unreachable.body')} /></main>;
  }
  const done = () => { setEntered(true); void queries.invalidateQueries(); };
  if (!state.data.set_up) return <Setup onDone={done} product={state.data.product} />;
  if (!state.data.signed_in) return <SignIn onDone={done} product={state.data.product} />;
  return <RouterProvider router={router} key={entered ? 'in' : 'first'} />;
}

export function ConsoleApp() {
  useTheme('dark');
  return <LanguageProvider>
    <QueryClientProvider client={client}><Gate /></QueryClientProvider>
  </LanguageProvider>;
}
