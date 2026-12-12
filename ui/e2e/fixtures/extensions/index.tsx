// A sample registry for e2e/extensions.spec.ts: what a build that adds screens puts in src/extensions/index.ts, including a page at
// /pricing with its own breadcrumb name.
import { useEffect, useState } from 'react';
import { Puzzle } from 'lucide-react';
import type { StudioExtensions } from '../../../src/extensions/types';
import { OwnerManagesBilling } from '../../../src/components/OwnerManagesBilling';
import { useAuth } from '../../../src/hooks/useAuth';
import { useText, type MessageKey } from '../../../src/i18n';

function SamplePanel() {
  const t = useText();
  return <p className="sample-extension-panel">{t('sample.panel' as MessageKey)}</p>;
}
function SamplePage() {
  const t = useText();
  return <h1>{t('sample.page' as MessageKey)}</h1>;
}
function SamplePricing() {
  const t = useText();
  // the owner's billing page: a team builder reads who manages it instead of being sent away without a word
  if (useAuth().role === 'builder') return <OwnerManagesBilling />;
  return <h1>{t('sample.pricing' as MessageKey)}</h1>;
}
/** A shell part: a note that appears when the page sends the sample event (as a dialog waits for a "payment needed" answer). */
function SampleShellPart() {
  const t = useText();
  const [seen, setSeen] = useState(false);
  useEffect(() => {
    const show = () => setSeen(true);
    window.addEventListener('sample:shell', show);
    return () => window.removeEventListener('sample:shell', show);
  }, []);
  return seen ? <p role="status" className="sample-shell-part">{t('sample.shell' as MessageKey)}</p> : null;
}
function SampleChip() {
  const t = useText();
  return <span className="sample-home-chip">{t('sample.chip' as MessageKey)}</span>;
}
function SampleAdminPanel({ tab }: { tab?: string }) {
  const t = useText();
  return <p className="sample-admin-panel">{t('sample.admin.panel' as MessageKey)} {tab ?? ''}</p>;
}

export const extensions: StudioExtensions = {
  routes: [{ path: 'sample-page', element: <SamplePage /> }, { path: 'pricing', element: <SamplePricing /> }],
  menuItems: [
    { id: 'sample', to: '/sample-page', label: 'sample.menu' },
    { id: 'never', to: '/sample-page', label: 'sample.hidden', useShown: () => false },
  ],
  usageTabs: [
    { id: 'sample', label: 'sample.tab', Panel: SamplePanel },
    { id: 'never', label: 'sample.hidden', Panel: SamplePanel, useShown: () => false },
  ],
  shell: [SampleShellPart],
  homeChips: [SampleChip],
  adminSections: [
    { id: 'sample', label: 'sample.admin', subtitle: 'sample.admin.sub', icon: Puzzle, Panel: SampleAdminPanel },
    { id: 'never', label: 'sample.hidden', subtitle: 'sample.hidden', icon: Puzzle, Panel: SampleAdminPanel, useShown: () => false },
  ],
  crumbs: { '/pricing': 'sample.crumb' },
};
