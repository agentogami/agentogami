import { useId, useState } from 'react';
import { useInfiniteQuery } from '@tanstack/react-query';
import { Pencil } from 'lucide-react';
import { readSourceText, readWholeText } from '../api/knowledgeCardsClient';
import type { KnowledgeSource } from '../api/knowledgeCardsClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useLanguage, useText } from '../i18n';
import { useNumber } from './hostPhrases';
import { Badge, Button } from './ui/primitives';
import '../chat/bidi.css';

const MAX_CORRECTION_BYTES = 25 * 1024 * 1024;   // the upload limit of any document (KnowledgeCard's MAX_DOCUMENT_BYTES)

/**  / the text the agent reads of one source, section by section in reading order, with the engine's own state of it (no
 * text, read from a scan and how well, pages the converter could not read). A document that is not a CSV can be corrected one section at a
 * time: the person types the text, `onCorrect` gets the whole document with that section changed, and the designer reads it in place of
 * the old text (the replace path). No model writes a correction. Everything shown is document text: plain text, never markup. */
export function KnowledgeText({ workspaceId, source, busy, onCorrect }: {
  workspaceId: string; source: KnowledgeSource; busy: boolean; onCorrect: (text: string) => Promise<boolean>;
}) {
  const t = useText();
  const num = useNumber();
  const { language } = useLanguage();
  const revision = useApiAuthRevision();
  const id = useId();
  const [editing, setEditing] = useState<number | null>(null);
  const [draft, setDraft] = useState('');
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const [asked, setAsked] = useState(false);
  const text = useInfiniteQuery({ queryKey: ['knowledge-text', revision, workspaceId, source.index, source.source_id, source.corrected_at ?? ''],
    retry: false, initialPageParam: 0,
    queryFn: ({ pageParam, signal }) => readSourceText(workspaceId, source.index, source.source_id, pageParam, 20, signal),
    getNextPageParam: last => last.offset + last.sections.length < last.total ? last.offset + last.sections.length : undefined });
  if (text.isPending) return <p role="status" className="knowledge-text-note">{t('knowledge.text.loading')}</p>;
  if (text.isError) return <div className="knowledge-text"><p role="alert">{t('knowledge.text.unreadable')}</p>
    <Button onClick={() => void text.refetch()}>{t('knowledge.retry')}</Button></div>;
  const first = text.data.pages[0];
  const sections = text.data.pages.flatMap(page => page.sections);
  const when = first.corrected_at ? new Date(first.corrected_at).toLocaleDateString(language === 'fa' ? 'fa' : 'en') : '';

  async function save(position: number) {
    setSaving(true); setError('');
    try {
      // the whole document with this section as the person typed it; a source with no text at all is what they typed
      const all = position < 0 ? [] : await readWholeText(workspaceId, source.index, source.source_id);
      if (position >= 0) all[position] = draft.trim();
      const whole = position < 0 ? draft.trim() : all.join('\n\n');
      if (!whole) { setError(t('knowledge.text.empty')); return; }
      if (new Blob([whole]).size > MAX_CORRECTION_BYTES) { setError(t('knowledge.text.tooLong')); return; }
      if (await onCorrect(whole)) { setEditing(null); setAsked(true); }
    } catch { setError(t('knowledge.text.saveFailed')); } finally { setSaving(false); }
  }
  const editor = (position: number) => <div className="knowledge-text-edit">
    <label htmlFor={`${id}-edit`}>{t('knowledge.text.editLabel')}</label>
    <p id={`${id}-hint`} className="knowledge-text-note">{t('knowledge.text.editHint')}</p>
    <textarea id={`${id}-edit`} dir="auto" className="bidi-auto" aria-describedby={`${id}-hint`} value={draft} rows={8}
      disabled={saving || busy} onChange={event => setDraft(event.target.value)} />
    <div className="knowledge-card-actions">
      <Button variant="primary" disabled={saving || busy || draft.trim() === ''} onClick={() => void save(position)}>
        {saving ? t('knowledge.text.saving') : t('knowledge.text.save')}</Button>
      <Button disabled={saving} onClick={() => { setEditing(null); setError(''); }}>{t('knowledge.text.cancel')}</Button>
    </div>
  </div>;
  return <div className="knowledge-text">
    {first.corrected_at && <p dir="auto" className="bidi-auto knowledge-text-note">{t('knowledge.text.corrected', { when })}</p>}
    {!first.ready && <p dir="auto" className="bidi-auto knowledge-text-note">{t('knowledge.source.noText')}</p>}
    {first.coverage_note && <p dir="auto" className="bidi-auto knowledge-text-note">{t('knowledge.text.coverage')}</p>}
    {!first.correctable && <p dir="auto" className="bidi-auto knowledge-text-note">{t(first.kind === 'page' ? 'knowledge.text.pageOnly' : 'knowledge.text.tableOnly')}</p>}
    {asked && <p role="status" dir="auto" className="bidi-auto">{t('knowledge.text.asked')}</p>}
    {error && <p role="alert" dir="auto" className="bidi-auto">{error}</p>}
    {sections.length === 0 && <div className="knowledge-text-empty">
      <p dir="auto" className="bidi-auto">{t('knowledge.text.none')}</p>
      {first.correctable && (editing === -1 ? editor(-1)
        : <Button disabled={busy || asked} onClick={() => { setDraft(''); setEditing(-1); }}><Pencil size={16} strokeWidth={1.75} aria-hidden="true" />{t('knowledge.text.type')}</Button>)}
    </div>}
    <ol className="knowledge-text-sections" aria-label={t('knowledge.text.title', { name: source.source })}>{sections.map((section, position) =>
      <li key={`${first.source_id}-${position}`} className="knowledge-text-section">
        <div className="knowledge-text-head">
          <span dir="auto" translate="no" className="bidi-auto knowledge-text-heading">{section.heading}</span>
          {section.ocr_quality != null && <Badge tone="warning">{t('knowledge.text.ocr', { n: num(Math.round(section.ocr_quality * 100)) })}</Badge>}
        </div>
        {editing === position ? editor(position) : <>
          <p dir="auto" translate="no" className="bidi-auto knowledge-text-body">{section.text}</p>
          {first.correctable && <Button disabled={busy || asked || editing !== null} aria-label={t('knowledge.text.correctLabel', { n: num(position + 1) })}
            onClick={() => { setDraft(section.text); setEditing(position); setError(''); }}>
            <Pencil size={16} strokeWidth={1.75} aria-hidden="true" />{t('knowledge.text.correct')}</Button>}
        </>}
      </li>)}</ol>
    {text.hasNextPage && <Button disabled={text.isFetchingNextPage} onClick={() => void text.fetchNextPage()}>
      {t('knowledge.text.more', { shown: num(sections.length), n: num(first.total) })}</Button>}
  </div>;
}
