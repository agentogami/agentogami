import { useEffect, useState, type RefObject } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import { BarChart3, CreditCard, Inbox as InboxIcon, KeyRound, LayoutGrid, Plus, Sparkles, SunMoon } from 'lucide-react';
import { homeClient } from '../api/homeClient';
import { shownAgentName } from '../hooks/agentName';
import { useAuth } from '../hooks/useAuth';
import { useBillingOff, useBillingOn } from '../hooks/useBilling';
import { useCreateAgent } from '../hooks/useCreateAgent';
import { useText } from '../i18n';
import { Button, Dialog } from './ui/primitives';
import { useTheme } from './ui/theme';

export function CommandPalette({
  open,
  onClose,
  authRevision,
  returnFocus,
}: {
  open: boolean;
  onClose: () => void;
  authRevision: number;
  returnFocus?: RefObject<HTMLElement>;
}) {
  const t = useText();
  const navigate = useNavigate();
  const auth = useAuth();
  const billing = useBillingOn();
  const billingOff = useBillingOff();
  const [, setTheme] = useTheme();
  const { createNewAgent } = useCreateAgent(authRevision);
  const [query, setQuery] = useState('');

  useEffect(() => { if (open) setQuery(''); }, [open]);

  const home = useQuery({
    queryKey: ['agent-home', authRevision],
    enabled: open && auth.loaded && (!auth.google || auth.signedIn),
    retry: false,
    staleTime: 15_000,
    queryFn: ({ signal }) => homeClient.read(signal),
  });

  const needle = query.trim().toLocaleLowerCase();
  const actions = [
    { key: 'new', label: t('shell.nav.newAgent'), icon: Plus, run: () => { onClose(); void createNewAgent(); } },
    { key: 'home', label: t('shell.nav.home'), icon: Sparkles, run: () => { onClose(); navigate('/'); } },
    { key: 'agents', label: t('shell.nav.agents'), icon: LayoutGrid, run: () => { onClose(); navigate('/agents'); } },
    { key: 'inbox', label: t('shell.nav.inbox'), icon: InboxIcon, run: () => { onClose(); navigate('/inbox'); } },
    { key: 'usage', label: t(billingOff ? 'shell.nav.usageShort' : 'shell.nav.usage'), icon: BarChart3, run: () => { onClose(); navigate('/usage'); } },
    { key: 'models', label: t('models.title'), icon: KeyRound, run: () => { onClose(); navigate('/settings/models'); } },
    ...(billing ? [{
      key: 'billing',
      label: t(auth.signedIn ? 'billing.menu.billing' : 'billing.menu.pricing'),
      icon: CreditCard,
      run: () => { onClose(); navigate(auth.signedIn ? '/settings/billing' : '/pricing'); },
    }] : []),
    {
      key: 'theme',
      label: t('shell.themeToggle'),
      icon: SunMoon,
      run: () => { setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'); onClose(); },
    },
  ].filter(item => !needle || item.label.toLocaleLowerCase().includes(needle));

  const matchingAgents = (home.data?.agents ?? [])
    .filter(agent => !needle || shownAgentName(agent.name, t).toLocaleLowerCase().includes(needle))
    .slice(0, 30);

  function activateFirst() {
    if (actions.length > 0 && needle) { actions[0].run(); return; }
    if (matchingAgents.length > 0) {
      onClose();
      navigate(`/workspaces/${encodeURIComponent(matchingAgents[0].workspace_id)}/agent/design`);
      return;
    }
    if (actions.length > 0) actions[0].run();
  }

  return <Dialog open={open} title={t('shell.cmdk.title')} onClose={onClose} returnFocus={returnFocus}>
    <div className="shell-cmdk">
      <div className="shell-cmdk-bar">
        <input
          data-dialog-autofocus=""
          type="text"
          role="searchbox"
          dir="auto"
          className="shell-cmdk-input"
          aria-label={t('shell.cmdk.placeholder')}
          placeholder={t('shell.cmdk.placeholder')}
          value={query}
          onChange={event => setQuery(event.target.value)}
          onKeyDown={event => {
            if (event.key === 'Escape') {
              event.preventDefault();
              event.stopPropagation();
              onClose();
              return;
            }
            if (event.key === 'Enter') {
              event.preventDefault();
              activateFirst();
            }
          }}
        />
        <Button variant="quiet" onClick={onClose}>{t('ui.cancel')}</Button>
      </div>
      <div className="shell-cmdk-list">
        {actions.length > 0 && <div className="shell-cmdk-section">
          <p className="shell-cmdk-heading">{t('shell.cmdk.groupActions')}</p>
          {actions.map(action => {
            const Icon = action.icon;
            return <button key={action.key} type="button" className="shell-cmdk-item" onClick={action.run}>
              <Icon aria-hidden="true" />
              <span>{action.label}</span>
            </button>;
          })}
        </div>}
        {matchingAgents.length > 0 && <div className="shell-cmdk-section">
          <p className="shell-cmdk-heading">{t('shell.cmdk.groupAgents')}</p>
          {matchingAgents.map(agent => <button key={agent.workspace_id} type="button" className="shell-cmdk-item"
            onClick={() => { onClose(); navigate(`/workspaces/${encodeURIComponent(agent.workspace_id)}/agent/design`); }}>
            <span className="shell-switcher-dot" data-status={agent.status} aria-hidden="true" />
            <span dir="auto" className="shell-switcher-name">{shownAgentName(agent.name, t)}</span>
          </button>)}
        </div>}
        {actions.length === 0 && matchingAgents.length === 0 && <p className="ui-secondary">{t('shell.cmdk.empty')}</p>}
      </div>
    </div>
  </Dialog>;
}
