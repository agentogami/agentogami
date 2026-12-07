import { Check, Circle } from 'lucide-react';
import type { ChecklistItem } from '../api/designerClient';
import { useText, type MessageKey } from '../i18n';
import { useNumber } from './hostPhrases';
import './DesignerChecklist.css';

const STATUS_WORDS: Record<ChecklistItem['status'], MessageKey> = {
  done: 'checklist.status.done', in_progress: 'checklist.status.inProgress', pending: 'checklist.status.pending',
};

/** the designer's own checklist, as its latest `update_checklist` call in a run left it (the saved transcript's `checklist` part).
 * It is labelled as the designer's plan: a done line is the designer's own tick, never a platform fact (built, tested and live are
 * shown from the platform's records elsewhere), so it is drawn in the brain's iris and neutrals, never in the mint of a passed test.
 * `working`: the run that wrote it is still on (its current line then carries the thinking ring, the AI's own motion). An empty list
 * (the designer cleared it) draws nothing. */
export function DesignerChecklist({ items, working }: { items: readonly ChecklistItem[]; working: boolean }) {
  const t = useText();
  const number = useNumber();
  if (items.length === 0) return null;
  const done = items.filter(item => item.status === 'done').length;
  return <section className="designer-checklist" aria-label={t('checklist.label')} data-working={working || undefined}>
    <p className="designer-checklist-head">
      <span className="designer-checklist-title">{t('checklist.title')}</span>
      <span className="designer-checklist-count">{t('checklist.count', { done: number(done), total: number(items.length) })}</span>
    </p>
    <ol className="designer-checklist-items">
      {items.map((item, index) => <li key={`${index}:${item.text}`} data-status={item.status}
        aria-current={item.status === 'in_progress' ? 'step' : undefined}>
        <span className="designer-checklist-mark" aria-hidden="true">
          {item.status === 'done' ? <Check size={12} strokeWidth={2.5} />
            : item.status === 'in_progress' ? (working ? <span className="designer-checklist-spin" /> : <span className="designer-checklist-dot" />)
            : <Circle size={12} strokeWidth={1.75} />}
        </span>
        <span className="designer-checklist-text" dir="auto">{item.text}</span>
        <span className="designer-checklist-hidden">{t(STATUS_WORDS[item.status])}</span>
      </li>)}
    </ol>
  </section>;
}
