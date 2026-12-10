// A sample registry for e2e/extensions.spec.ts: what a build that adds screens puts in src/extensions/index.ts.
import type { StudioExtensions } from '../../../src/extensions/types';
import { useText, type MessageKey } from '../../../src/i18n';

function SamplePanel() {
  const t = useText();
  return <p className="sample-extension-panel">{t('sample.panel' as MessageKey)}</p>;
}
function SamplePage() {
  const t = useText();
  return <h1>{t('sample.page' as MessageKey)}</h1>;
}

export const extensions: StudioExtensions = {
  routes: [{ path: 'sample-page', element: <SamplePage /> }],
  menuItems: [
    { id: 'sample', to: '/sample-page', label: 'sample.menu' },
    { id: 'never', to: '/sample-page', label: 'sample.hidden', useShown: () => false },
  ],
  usageTabs: [
    { id: 'sample', label: 'sample.tab', Panel: SamplePanel },
    { id: 'never', label: 'sample.hidden', Panel: SamplePanel, useShown: () => false },
  ],
};
