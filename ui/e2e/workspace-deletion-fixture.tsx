import { createRoot } from 'react-dom/client';
import { WorkspaceDeletion } from '../src/components/WorkspaceDeletion';
import { LanguageProvider } from '../src/i18n';
import { useTheme } from '../src/components/ui/theme';
import '../src/index.css';

//  S10 fixture: the deletion confirmation alone on a page, with no host (the spec answers /api/workspaces/*).
// ?dir=rtl lays the page out right to left; ?lang=fa shows Studio's Persian words (the catalogue), right to left. `data-deleted` is set when the component says the workspace is gone.
function Fixture() {
  useTheme();
  const search = new URLSearchParams(location.search);
  if (search.get('dir') === 'rtl') { document.documentElement.dir = 'rtl'; document.documentElement.lang = 'fa'; }
  const page = <main id="main-content" className="p-4">
    <h1>Workspace settings</h1>
    <WorkspaceDeletion workspaceId={search.get('ws') ?? 'ws_0123456789ab'} onDeleted={() => { document.body.dataset.deleted = 'yes'; }} />
  </main>;
  const language = search.get('lang');
  return language ? <LanguageProvider initial={language}>{page}</LanguageProvider> : page;
}
createRoot(document.getElementById('root')!).render(<Fixture />);
