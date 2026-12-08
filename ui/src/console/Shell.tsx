import { useEffect, useRef, useState } from 'react';
import { NavLink, Outlet, useLocation } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import {
  BookOpen, ChartColumn, Flag, Gauge, KeyRound, LayoutDashboard, Menu, MessagesSquare, Radio, Server, Settings, Wrench, X,
  type LucideIcon,
} from 'lucide-react';
import { Logo } from '@agentogami/brand';
import { useText, type MessageKey } from '../i18n';
import { consoleApi } from './api';
import { AgentTile, ThemeButton, ranges, useCount, useRange } from './parts';
import { zone } from './format';

type Item = { to: string; icon: LucideIcon; key: MessageKey; end?: boolean };
const items: Item[] = [
  { to: '/', icon: LayoutDashboard, key: 'owner.nav.overview', end: true },
  { to: '/conversations', icon: MessagesSquare, key: 'owner.nav.conversations' },
  { to: '/usage', icon: ChartColumn, key: 'owner.nav.usage' },
  { to: '/models', icon: KeyRound, key: 'owner.nav.models' },
  { to: '/tools', icon: Wrench, key: 'owner.nav.tools' },
  { to: '/quality', icon: Gauge, key: 'owner.nav.quality' },
  { to: '/flags', icon: Flag, key: 'owner.nav.flags' },
  { to: '/knowledge', icon: BookOpen, key: 'owner.nav.knowledge' },
  { to: '/channels', icon: Radio, key: 'owner.nav.channels' },
  { to: '/system', icon: Server, key: 'owner.nav.system' },
  { to: '/settings', icon: Settings, key: 'owner.nav.settings' },
];

/** The agent's name, live state and the owner's open items, which the shell shows on every page. */
export function useAgent() {
  // The same query key as the screen's overview (the range the owner chose), so the shell adds no second aggregate.
  const [range] = useRange();
  const hours = ranges[range].hours;
  const system = useQuery({ queryKey: ['system'], queryFn: consoleApi.system, refetchInterval: 30_000 });
  const overview = useQuery({ queryKey: ['overview', hours, zone()], queryFn: () => consoleApi.overview(hours, zone()), refetchInterval: 15_000 });
  const name = system.data?.agent.title ?? system.data?.agent.name ?? '';
  const serving = overview.data?.serving ?? system.data?.serving ?? false;
  const open = overview.data?.needs_you;
  const needs = open ? open.approvals_waiting + open.approvals_expired + open.unknown_writes : 0;
  return { system: system.data, name, serving, needs, product: system.data?.product ?? 'agentogami' };
}

function Navigation({ needs, onPick }: { needs: number; onPick?: () => void }) {
  const t = useText();
  const count = useCount();
  return <nav aria-label={t('owner.nav.label')} className="oc-nav">
    {items.map(item => <NavLink key={item.to} to={item.to} end={item.end} onClick={onPick}
      className={({ isActive }) => `oc-nav-item${isActive ? ' is-active' : ''}`}>
      <item.icon aria-hidden="true" strokeWidth={1.75} /><span>{t(item.key)}</span>
      {item.to === '/tools' && needs > 0 && <span className="oc-nav-count" aria-label={count('owner.nav.needs', needs)}>{needs}</span>}
    </NavLink>)}
  </nav>;
}

function Identity({ name, serving, version }: { name: string; serving: boolean; version: string }) {
  const t = useText();
  return <div className="oc-identity">
    <AgentTile name={name || t('owner.agent.fallback')} live={serving} />
    <div className="oc-identity-text">
      <span className="oc-identity-name" dir="auto">{name || t('owner.agent.fallback')}</span>
      <span className={serving ? 'oc-identity-state is-live' : 'oc-identity-state'}>
        {serving ? t('owner.agent.live') : t('owner.agent.down')}{version && ` · ${version}`}</span>
    </div>
  </div>;
}

function Footer({ product }: { product: string }) {
  const t = useText();
  return <div className="oc-sidebar-foot">
    <Logo height={20} name={product} />
    <span>{t('owner.local')}</span>
  </div>;
}

export function Shell() {
  const t = useText();
  const { name, serving, needs, product, system } = useAgent();
  const version = system?.spec_hash ? system.spec_hash.slice(0, 7) : '';
  const [open, setOpen] = useState(false);
  const drawer = useRef<HTMLDialogElement>(null);
  const location = useLocation();
  useEffect(() => { setOpen(false); }, [location.pathname]);
  useEffect(() => {
    const element = drawer.current;
    if (!element) return;
    if (open && !element.open) element.showModal();
    if (!open && element.open) element.close();
  }, [open]);
  useEffect(() => { document.title = name ? t('owner.titleNamed', { name }) : t('owner.title'); }, [name, t]);
  return <div className="oc-shell">
    <a href="#oc-main" className="oc-skip">{t('owner.skip')}</a>
    <aside className="oc-sidebar"><div className="oc-sidebar-inner">
      <Identity name={name} serving={serving} version={version} />
      <Navigation needs={needs} />
      <Footer product={product} />
    </div></aside>
    <div className="oc-body">
      <header className="oc-topbar">
        <button type="button" className="oc-icon-button" aria-label={t('owner.menu.open')} aria-expanded={open}
          onClick={() => setOpen(true)}><Menu aria-hidden="true" strokeWidth={1.75} /></button>
        <Identity name={name} serving={serving} version="" />
        <ThemeButton />
      </header>
      <dialog ref={drawer} className="oc-drawer" aria-label={t('owner.nav.label')} onCancel={event => { event.preventDefault(); setOpen(false); }}
        onClick={event => { if (event.target === event.currentTarget) setOpen(false); }}>
        <div className="oc-drawer-panel">
          <div className="oc-drawer-head">
            <Identity name={name} serving={serving} version={version} />
            <button type="button" className="oc-icon-button" aria-label={t('owner.menu.close')} onClick={() => setOpen(false)}>
              <X aria-hidden="true" strokeWidth={1.75} /></button>
          </div>
          <Navigation needs={needs} onPick={() => setOpen(false)} />
          <Footer product={product} />
        </div>
      </dialog>
      <main id="oc-main" className="oc-main" tabIndex={-1}><Outlet /></main>
    </div>
  </div>;
}
