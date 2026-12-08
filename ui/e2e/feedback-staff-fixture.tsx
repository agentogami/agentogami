import { createRoot } from 'react-dom/client';
import { FeedbackFlag } from '../src/components/FeedbackFlag';
import { FeedbackSettings } from '../src/components/FeedbackSettings';
import { useTheme } from '../src/components/ui/theme';
import '../src/index.css';

// 05.55 fixture: the two staff components on one page, with no host: the spec answers /api/feedback/*.
// ?workspace=ws_... gives the workspace switch (else the deployment's); ?dir=rtl lays the page out right to left.
function Fixture() {
  useTheme();
  const search = new URLSearchParams(location.search);
  const workspace = search.get('workspace') ?? undefined;
  if (search.get('dir') === 'rtl') { document.documentElement.dir = 'rtl'; document.documentElement.lang = 'fa'; }
  return <main id="main-content" className="p-4">
    <h1>Try &amp; runs</h1>
    <section aria-label="Agent response"><p>Your order has shipped.</p><FeedbackFlag runId="run_0123456789abcdef0123456789abcdef" /></section>
    <FeedbackSettings workspaceId={workspace} />
  </main>;
}
createRoot(document.getElementById('root')!).render(<Fixture />);
