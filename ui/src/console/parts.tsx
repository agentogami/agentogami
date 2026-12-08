import { Fragment, useCallback, useMemo, type ReactNode } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Moon, Sun } from 'lucide-react';
import { hasMessage, useLanguage, useText, type MessageKey } from '../i18n';
import { useTheme } from '../components/ui/theme';
import * as format from './format';

/** The page's number words, in the page language. */
export function useFormat() {
  const { language } = useLanguage();
  return useMemo(() => ({
    language,
    money: (micro: number, currency: string | null) => format.money(micro, currency, language),
    number: (value: number, digits = 0) => format.number(value, language, digits),
    compact: (value: number) => format.compact(value, language),
    percent: (fraction: number) => format.percent(fraction, language),
    seconds: (ms: number | null, inSeconds = false) => format.seconds(ms, language, inSeconds),
    bytes: (value: number) => format.bytes(value, language),
    when: (iso: string | null) => format.when(iso, language),
    ago: (iso: string | null) => format.ago(iso, language),
    bucket: (start: string, unit: 'hour' | 'day') => format.bucketLabel(start, unit, language),
    day: (day: string) => format.dayLabel(day, language),
  }), [language]);
}

/** A counted phrase ("12 conversations"): its `.one` message for exactly one, where a language has one (English does;
 * Persian keeps the noun singular after any number, so its `.one` repeats the other). */
export function useCount() {
  const t = useText();
  const f = useFormat();
  return useCallback((key: MessageKey, count: number, vars: Record<string, string | number> = {}) => {
    const one = `${key}.one`;
    return t(count === 1 && hasMessage(one) ? one : key, { ...vars, count: f.number(count) });
  }, [t, f]);
}

/** A message whose `{name}` slots hold page elements (a bold figure, a link), so each language orders its own sentence
 * rather than the page gluing fragments together in English order. */
export function Rich({ text, parts }: { text: string; parts: Record<string, ReactNode> }) {
  return <>{text.split(/\{(\w+)\}/).map((piece, index) => index % 2
    ? <Fragment key={index}>{piece in parts ? parts[piece] : `{${piece}}`}</Fragment> : piece)}</>;
}

export const ranges = { day: { hours: 24, days: 1 }, week: { hours: 168, days: 7 }, month: { hours: 720, days: 30 } } as const;
export type Range = keyof typeof ranges;
const rangeKey = 'agentogami_console_range';

/** The time range the screens share: in the address (so a link keeps it), else the last one chosen in this browser. */
export function useRange(): [Range, (range: Range) => void] {
  const [params, setParams] = useSearchParams();
  const fromUrl = params.get('range');
  let stored: string | null = null;
  try { stored = localStorage.getItem(rangeKey); } catch { /* storage blocked */ }
  const range = (fromUrl && fromUrl in ranges ? fromUrl : stored && stored in ranges ? stored : 'day') as Range;
  const set = useCallback((next: Range) => {
    try { localStorage.setItem(rangeKey, next); } catch { /* the choice lasts until reload */ }
    setParams(current => { const copy = new URLSearchParams(current); copy.set('range', next); return copy; }, { replace: true });
  }, [setParams]);
  return [range, set];
}

/** The range buttons; `choices` leaves out a range a screen cannot show (a per-day chart needs more than one day). */
export function RangePicker({ value, onChange, choices = Object.keys(ranges) as Range[] }: {
  value: Range; onChange: (range: Range) => void; choices?: Range[];
}) {
  const t = useText();
  return <div role="group" aria-label={t('owner.range.label')} className="oc-range">
    {choices.map(range => <button key={range} type="button" aria-pressed={value === range}
      onClick={() => onChange(range)}>{t(`owner.range.${range}` as MessageKey)}</button>)}
  </div>;
}

export function ThemeButton() {
  const [, setTheme] = useTheme('dark');
  const t = useText();
  return <button type="button" className="oc-icon-button" aria-label={t('owner.theme')}
    onClick={() => setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark')}>
    <Sun className="oc-theme-light" aria-hidden="true" strokeWidth={1.75} />
    <Moon className="oc-theme-dark" aria-hidden="true" strokeWidth={1.75} />
  </button>;
}

export function PageHeader({ title, subtitle, children }: { title: string; subtitle?: ReactNode; children?: ReactNode }) {
  return <header className="oc-page-header">
    <div className="oc-page-title"><h1>{title}</h1>{subtitle && <p>{subtitle}</p>}</div>
    {children && <div className="oc-page-actions">{children}</div>}
  </header>;
}

/** A panel of the page: a title, an optional link or note on the right, and its content. */
export function Panel({ title, aside, className = '', children, label }: {
  title?: string; aside?: ReactNode; className?: string; children: ReactNode; label?: string;
}) {
  return <section className={`oc-panel ${className}`.trim()} aria-label={title ? undefined : label}>
    {(title || aside) && <div className="oc-panel-head">{title && <h2>{title}</h2>}{aside}</div>}
    {children}
  </section>;
}

/** One fact: a label on the left, its value on the right. */
export function Fact({ label, value, tone }: { label: ReactNode; value: ReactNode; tone?: 'muted' | 'success' | 'warning' | 'danger' }) {
  return <div className="oc-fact"><span className="oc-fact-label">{label}</span>
    <span className={`oc-fact-value${tone ? ` oc-tone-${tone}` : ''}`}>{value}</span></div>;
}

/** A big figure with its unit or note beside it. */
export function Figure({ value, note }: { value: ReactNode; note?: ReactNode }) {
  return <div className="oc-figure"><span className="oc-figure-value">{value}</span>{note && <span className="oc-figure-note">{note}</span>}</div>;
}

export function Skeleton({ rows = 3 }: { rows?: number }) {
  const t = useText();
  return <div className="oc-skeleton" role="status" aria-label={t('ui.loading')}>
    {Array.from({ length: rows }, (_, index) => <span key={index} />)}
  </div>;
}

/** A calm line for a list with nothing in it yet. */
export function Nothing({ children }: { children: ReactNode }) {
  return <p className="oc-nothing">{children}</p>;
}

/** The agent's initials in a tile, with its live dot when it serves. */
export function AgentTile({ name, live }: { name: string; live: boolean }) {
  const initials = name.split(/\s+/).filter(Boolean).slice(0, 2).map(word => [...word][0]?.toUpperCase() ?? '').join('') || 'A';
  return <span className="oc-agent-tile" aria-hidden="true">{initials}{live && <span className="live-dot oc-agent-dot" />}</span>;
}

export function channelKey(channel: string): MessageKey {
  return (channel === 'widget' || channel === 'api' || channel === 'test' ? `owner.channel.${channel}` : 'owner.channel.staff') as MessageKey;
}
