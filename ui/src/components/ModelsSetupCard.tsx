import { useState } from 'react';
import { Link } from 'react-router-dom';
import { HardDrive, KeyRound, X } from 'lucide-react';
import { useProvidersView } from '../hooks/useProviders';
import { useText } from '../i18n';
import { Button, IconTile } from './ui/primitives';
import '../screens/ModelsProviders.css';

const DISMISSED = 'agentogami:models-setup-dismissed';
function readDismissed(): boolean {
  try { return localStorage.getItem(DISMISSED) === '1'; } catch { return false; }
}

/** Home's first-run card on a self-hosted install that cannot run any model yet (`configured_count` 0). Never on Cloud, gone once a
 * provider is connected, and dismissible (remembered in this browser). A host without the providers routes shows nothing. */
export function ModelsSetupCard() {
  const t = useText();
  const view = useProvidersView();
  const [dismissed, setDismissed] = useState(readDismissed);
  const data = view.data;
  if (dismissed || !data || data.deployment_mode !== 'self_hosted' || data.configured_count !== 0) return null;
  return <section className="models-setup" aria-labelledby="models-setup-title">
    <div className="models-setup-top">
      <IconTile icon={KeyRound} />
      <div>
        <h2 id="models-setup-title">{t('models.firstRun.title')}</h2>
        <p>{t('models.firstRun.text')}</p>
      </div>
      <Button variant="quiet" className="models-setup-close" aria-label={t('models.firstRun.dismiss')} onClick={() => {
        setDismissed(true);
        try { localStorage.setItem(DISMISSED, '1'); } catch { /* dismissed for this visit only */ }
      }}><X aria-hidden="true" strokeWidth={1.75} /></Button>
    </div>
    <div className="models-setup-actions">
      <Link className="ui-button ui-button--primary" to="/settings/models?tab=keys"><KeyRound aria-hidden="true" strokeWidth={1.75} />{t('models.firstRun.keys')}</Link>
      <Link className="ui-button ui-button--secondary" to="/settings/models?tab=local"><HardDrive aria-hidden="true" strokeWidth={1.75} />{t('models.firstRun.local')}</Link>
    </div>
  </section>;
}
