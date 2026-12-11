import { useCallback } from 'react';
import { BookOpen, Coins, Copy, Cpu, Gauge, Receipt, UserRound, Users, Wallet, type LucideIcon } from 'lucide-react';
import { useQuery } from '@tanstack/react-query';
import { Link, Navigate, useParams } from 'react-router-dom';
import { ApiFixError } from '../api/client';
import { homeClient } from '../api/homeClient';
import { useOperatorAccess } from '../api/operatorClient';
import type { AdminTenants, AgentHome } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useBillingCatalog } from '../hooks/useBilling';
import { useText, type MessageKey } from '../i18n';
import { Button, ErrorState, Loader } from '../components/ui/primitives';
import { AdminModels, SystemCard } from './AdminInfo';
import { AdminPeople } from './AdminPeople';
import { AdminCopies } from './AdminCopies';
import { AdminBrainSkills, useBrainSkillsOn } from './AdminBrainSkills';
import { AdminBilling, isAdminBillingTab } from './AdminBilling';
import { SpendingLimits } from './SpendingLimits';
import { extensions } from '../extensions';
import { builtInBilling, useShownStates, type ExtensionAdminSection } from '../extensions/types';
import './OperatorArea.css';

// The native host has one operator permission for all current admin reads.
// People joins the sections; Models and the System card are read-only views of the deploy file and the host.
//  (B7): Billing joins them, but only when the host has billing on (GET /api/billing/plans is not 404).
// 2026-11-04 (owner, production): sections and lines with nothing behind them yet (Audit, agent health, tenant name and
// directory, usage history) are hidden instead of saying "Not available yet".
// SK-A3: Brain skills joins them on the brain host only (the system card's `brain_skills`).
const sections = ['overview', 'people', 'tenants', 'usage', 'budgets', 'models', 'skills', 'copies', 'billing'] as const;
type Section = (typeof sections)[number];
// Design kit v2 sidebar navigation: one lucide icon per destination (decoration; the word is the name).
const sectionIcons: Record<Section, LucideIcon> = { overview: Gauge, people: UserRound, tenants: Users, usage: Coins, budgets: Wallet, models: Cpu, skills: BookOpen, copies: Copy, billing: Receipt };
const sectionKey = (section: Section) => `admin.section.${section}` as MessageKey;
// A build's own sections (src/extensions) come after Studio's; with its own billing screens, Studio's Billing section steps aside.
const ownSections = builtInBilling(extensions) ? sections : sections.filter(path => path !== 'billing');
const extensionSections = extensions.adminSections ?? [];

/** 05.29 / durable destinations, per Hermes DESIGN.md:46-62. */
export function AdminConsole() {
  const access = useOperatorAccess();
  const t = useText();
  const { section, tab } = useParams();
  const billing = useBillingCatalog();
  const brainSkills = useBrainSkillsOn();
  const addedStates = useShownStates(extensionSections);
  const added = extensionSections.filter((_, index) => addedStates[index] === true);
  // When the section links sit in a scrolling row (a narrow area), the current one is brought into view.
  const bringIntoView = useCallback((link: HTMLAnchorElement | null) => link?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' }), []);
  // An added section whose useShown is not known yet (undefined) is waited for when the address names it
  const addedWaiting = extensionSections.some((item, index) => item.id === section && addedStates[index] === undefined);
  const visible = ownSections.filter(path => (path !== 'billing' || Boolean(billing.data)) && (path !== 'skills' || brainSkills.on));
  if (access.isLoading || (section === 'billing' && builtInBilling(extensions) && billing.isLoading) || (section === 'skills' && brainSkills.loading) || addedWaiting) return <Loader label={t('admin.checking')} />;
  if (access.isError || !access.data) {
    const denied = access.error instanceof ApiFixError && [401, 403, 404].includes(access.error.status);
    return <section className="operator-area"><ErrorState title={t(denied ? 'admin.denied.title' : 'admin.unavailable.title')}
      description={t(denied ? 'admin.denied.body' : 'admin.unavailable.body')}>
      <Button onClick={() => void access.refetch()}>{t('admin.checkAgain')}</Button><Link to="/">{t('admin.back')}</Link>
    </ErrorState></section>;
  }
  if (!section) return <Navigate replace to={`/admin/${sections[0]}`} />;   // all sections require the same existing server permission
  const current = visible.find(path => path === section);
  const extra: ExtensionAdminSection | undefined = current ? undefined : added.find(item => item.id === section);
  if (!current && !extra) return <section className="operator-area"><ErrorState title={t('admin.notFound.title')} description={t('admin.notFound.body')}>
    <Link to={`/admin/${sections[0]}`}>{t('admin.openOverview')}</Link></ErrorState></section>;
  if (current === 'billing' && !isAdminBillingTab(tab)) return <Navigate replace to="/admin/billing/overview" />;
  const subtitle = extra ? extra.subtitle as MessageKey : current === 'copies' ? 'admin.sub.copies' : current === 'billing' ? 'admin.sub.billing' : current === 'budgets' ? 'admin.sub.budgets' : current === 'people' ? 'admin.sub.people' : current === 'models' ? 'admin.sub.models' : current === 'skills' ? 'admin.sub.skills' : 'admin.sub.default';
  return <section className="operator-area" aria-label={t('admin.area')}><div className="operator-layout">
    <aside className="operator-sidebar"><h2>{t('admin.area')}</h2>
      <nav aria-label={t('admin.sections.label')}>{visible.map(path => <Link key={path} to={`/admin/${path}`}
        ref={section === path ? bringIntoView : undefined} aria-current={section === path ? 'page' : undefined}>{(() => { const Icon = sectionIcons[path]; return <Icon aria-hidden="true" strokeWidth={1.75} />; })()}{t(sectionKey(path))}</Link>)}
        {added.map(item => <Link key={item.id} to={`/admin/${item.id}`} ref={section === item.id ? bringIntoView : undefined} aria-current={section === item.id ? 'page' : undefined}>
          <item.icon aria-hidden="true" strokeWidth={1.75} />{t(item.label as MessageKey)}</Link>)}</nav>
    </aside>
    <div className="operator-content"><h1>{extra ? t(extra.label as MessageKey) : t(sectionKey(current!))}</h1>
      <p className="ui-secondary">{t(subtitle)}</p>
      {extra ? <extra.Panel key={section} tab={tab} /> : <OperatorSection key={section} section={current!} tab={tab} tenants={access.data} />}
    </div>
  </div></section>;
}

function OperatorSection({ section, tab, tenants }: { section: Section; tab: string | undefined; tenants: AdminTenants }) {
  const t = useText();
  if (section === 'billing' && isAdminBillingTab(tab)) return <AdminBilling tab={tab} />;
  if (section === 'models') return <AdminModels />;
  if (section === 'copies') return <AdminCopies />;
  if (section === 'skills') return <AdminBrainSkills />;
  if (section === 'people') return <AdminPeople />;
  if (section === 'usage') return <Usage tenants={tenants} />;
  if (section === 'budgets') return <SpendingLimits />;
  return <>
    {section === 'overview' ? <>
      <p>{t('admin.overview.records')}</p>
      <SystemCard />
      <p>{t('admin.overview.approvals', { count: tenants.tenants.reduce((count, tenant) => count + tenant.pending_approvals, 0) })}</p>
      <p className="ui-secondary">{t('admin.overview.note')}</p>
    </> : null}
    <OwnAgents />
    <details className="operator-details"><summary>{t('admin.details')}</summary><p>{t('admin.details.scoped')}</p>
      <pre>{JSON.stringify(tenants, null, 2)}</pre>
    </details>
  </>;
}

function OwnAgents() {
  const revision = useApiAuthRevision();
  const t = useText();
  const agents = useQuery({ queryKey: ['agent-home', revision], queryFn: ({ signal }) => homeClient.read(signal), retry: false });
  return <section aria-label={t('admin.agents.heading')}><h2>{t('admin.agents.heading')}</h2>
    <p className="ui-secondary">{t('admin.agents.note')}</p>
    {agents.isLoading && <Loader label={t('admin.agents.loading')} />}
    {agents.isError && <ErrorState title={t('admin.agents.errorTitle')} description={t('admin.agents.errorBody')}>
      <Button onClick={() => void agents.refetch()}>{t('admin.agents.retry')}</Button></ErrorState>}
    {agents.data && !agents.isError && <AgentLinks agents={agents.data} />}
  </section>;
}

function AgentLinks({ agents }: { agents: AgentHome }) {
  const t = useText();
  if (!agents.agents.length) return <p>{t('admin.agents.none')}</p>;
  return <ul className="operator-agent-list">{agents.agents.map(agent => <li key={agent.workspace_id}>
    <Link to={`/workspaces/${encodeURIComponent(agent.workspace_id)}/agent/design`}>{agent.name}</Link>
  </li>)}</ul>;
}

function Usage({ tenants }: { tenants: AdminTenants }) {
  const t = useText();
  const budgets = tenants.tenants.flatMap(tenant => tenant.budget_scopes);
  return <>
    {/*  (3): spend per person lives on People (read from the same budget rows); it is linked, not repeated. */}
    <p>{t('admin.usage.perPerson')} <Link to="/admin/people">{t('admin.usage.openPeople')}</Link></p>
    <h2>{t('admin.usage.stored')}</h2><p className="ui-secondary">{t('admin.usage.storedNote')}</p>
    {budgets.length === 0 ? <p>{t('admin.usage.none')}</p> : <ul className="operator-budget-list">
      {budgets.map(budget => <li key={`${budget.kind}:${budget.key}:${budget.period}`}>
        <h3>{t(budget.kind === 'principal' ? 'admin.usage.account' : budget.kind === 'tenant' ? 'admin.usage.tenant' : 'admin.usage.scoped')}</h3>
        <p>{t('admin.usage.period', { period: budget.period })}</p><dl>
          <dt>{t('admin.usage.allowance')}</dt><dd>{amount(budget.allowance, budget.currency)}</dd>
          <dt>{t('admin.usage.spent')}</dt><dd>{amount(budget.settled, budget.currency)}</dd>
          <dt>{t('admin.usage.reserved')}</dt><dd>{amount(budget.held, budget.currency)}</dd>
        </dl>
      </li>)}
    </ul>}
  </>;
}

function amount(value: number, currency: string) {
  // Native AdminBudgetScope stores currency micro-units, never float dollars.
  return `${(value / 1_000_000).toFixed(6)} ${currency}`;
}
