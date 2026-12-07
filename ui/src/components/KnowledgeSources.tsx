import { useId, useState } from 'react';
import type { KnowledgeSource } from '../api/knowledgeCardsClient';
import { FileText } from 'lucide-react';
import { Badge, Button, Card } from './ui/primitives';
import { KnowledgeText } from './KnowledgeText';
import { useLanguage, useText } from '../i18n';
import '../chat/bidi.css';

/** P70: what the agent has read, one line per file or page, each with "Remove from the agent". Pressing it only asks: the
 * removal is issued after the person confirms on the line itself, and the designer then deletes exactly that source (the
 * host-issued selection is the approval, as for a reading). `asked` are the sources whose removal was handed to the designer
 * and has not shown up in the list yet. */
export function KnowledgeSources({ sources, asked, busy, onRemove, live = false, workspaceId, onCorrect }: {
  sources: ReadonlyArray<KnowledgeSource>; asked: ReadonlySet<string>; busy: boolean; onRemove: (source: KnowledgeSource) => Promise<boolean>;
  /**  / with a workspace, each source opens to the text the agent reads; `onCorrect` hands the person's corrected text to the designer. */
  workspaceId?: string; onCorrect?: (source: KnowledgeSource, text: string) => Promise<boolean>;
  /** A live customer agent keeps reading a removed document until a new version goes live, so the confirmation says that instead of "deleted from what the agent knows". */
  live?: boolean;
}) {
  const t = useText();
  const id = useId();
  const [confirming, setConfirming] = useState('');
  const [reading, setReading] = useState('');
  const { language } = useLanguage();
  if (sources.length === 0) return null;
  return <Card aria-label="What your agent has read" className="knowledge-card">
    <h3>{t('knowledge.source.title')}</h3>
    <ul className="knowledge-sources">{sources.map(source => <li key={source.source_id} className="knowledge-source">
      <span id={`${id}-${source.source_id}`} dir="auto" translate="no" className="bidi-auto knowledge-source-name">{source.source}</span>
      {source.summary?.state === 'done' && source.summary.text && <details className="knowledge-source-summary">
        <summary>{t('knowledge.summary.show')} <Badge tone="ai">{t('knowledge.summary.badge')}</Badge></summary>
        <p dir="auto" className="bidi-auto knowledge-source-summary-text">{source.summary.text}</p>
        <p className="knowledge-source-summary-note">{t('knowledge.summary.note')}</p>
      </details>}
      {source.summary?.state === 'writing' && <p role="status" dir="auto" className="bidi-auto knowledge-source-summary-note">{t('knowledge.summary.writing')}</p>}
      {source.summary?.state === 'failed' && <p dir="auto" className="bidi-auto knowledge-source-summary-note">{t('knowledge.summary.failed')}</p>}
      {source.summary?.state === 'unfinished' && <p dir="auto" className="bidi-auto knowledge-source-summary-note">{t('knowledge.summary.unfinished')}</p>}
      {/* a source with no text is never shown as read; the OCR state is the engine's, in plain words */}
      {source.ready === false && <p dir="auto" className="bidi-auto knowledge-source-summary-note">{t('knowledge.source.noText')}</p>}
      {source.ocr && <p role={source.ocr === 'waiting' ? 'status' : undefined} dir="auto" className="bidi-auto knowledge-source-summary-note">
        {t(source.ocr === 'waiting' ? 'knowledge.source.ocrWaiting' : source.ocr === 'off' ? 'knowledge.source.ocrOff' : 'knowledge.source.ocrFailed')}</p>}
      {source.corrected_at && <p dir="auto" className="bidi-auto knowledge-source-summary-note">{t('knowledge.source.corrected', {
        when: new Date(source.corrected_at).toLocaleDateString(language === 'fa' ? 'fa' : 'en') })}</p>}
      {workspaceId && !asked.has(source.source_id) && <Button aria-expanded={reading === source.source_id} aria-describedby={`${id}-${source.source_id}`}
        onClick={() => setReading(current => current === source.source_id ? '' : source.source_id)}>
        <FileText size={16} strokeWidth={1.75} aria-hidden="true" />{t(reading === source.source_id ? 'knowledge.text.hide' : 'knowledge.text.show')}</Button>}
      {asked.has(source.source_id) ? <span role="status">{t('knowledge.source.asked')}</span>
        : confirming === source.source_id ? <div role="group" aria-label="Confirm removal" className="knowledge-source-confirm">
          <p dir="auto" className="bidi-auto">{t(live ? 'knowledge.source.confirmLive' : 'knowledge.source.confirm', { name: source.source })}</p>
          <div className="knowledge-card-actions">
            <Button variant="danger" disabled={busy} onClick={() => { void onRemove(source).then(() => setConfirming('')); }}>{t('knowledge.source.confirmYes')}</Button>
            <Button disabled={busy} onClick={() => setConfirming('')}>{t('knowledge.source.keep')}</Button>
          </div></div>
        : <Button disabled={busy} aria-describedby={`${id}-${source.source_id}`} onClick={() => setConfirming(source.source_id)}>{t('knowledge.source.remove')}</Button>}
      {workspaceId && !asked.has(source.source_id) && reading === source.source_id && <KnowledgeText workspaceId={workspaceId} source={source} busy={busy}
        onCorrect={text => onCorrect ? onCorrect(source, text) : Promise.resolve(false)} />}
    </li>)}</ul>
  </Card>;
}
