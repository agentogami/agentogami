import { Plus, Tag, Trash2 } from 'lucide-react';
import { useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiFixError } from '../api/client';
import { readTags, saveTags, type ConversationTagsRecord, type TagDraft } from '../api/tagsClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText } from '../i18n';
import { useNumber } from './hostPhrases';
import { Button, ErrorState, Field, Loader } from './ui/primitives';
import './TagSettings.css';

/** the host's limits (contracts.MAX_CONVERSATION_TAGS, TAG_LABEL_CHARS, TAG_MEANING_CHARS), checked again there. */
export const MAX_TAGS = 30;
export const LABEL_CHARS = 60;
export const MEANING_CHARS = 300;

/** The agent's tag list, shared by Settings and the Conversations inbox (one query, so a save shows in both). */
export function useTags(workspaceId: string) {
  const revision = useApiAuthRevision();
  return useQuery({ queryKey: ['conversation-tags', revision, workspaceId], retry: false,
    queryFn: ({ signal }) => readTags(workspaceId, signal) });
}

type Row = TagDraft & { key: string };
const oneLine = (text: string) => text.replace(/[\r\n\t]/g, ' ');
let made = 0;
const rowOf = (tag: TagDraft): Row => ({ ...tag, key: tag.id ?? `new-${(made += 1)}` });

/**  (the owner's decision of 2026-11-29): the client writes the agent's conversation tags, each with a one-line meaning. The live
 * agent picks at most one per answer from this closed list and never invents one; the counts in Conversations come from what was
 * recorded. Add, rename, explain, remove; a few suggestions come from the agent's purpose line (the host's code, no model). The list
 * reaches the agent with its next version, which the page says. */
export function TagSettings({ workspaceId }: { workspaceId: string }) {
  const t = useText();
  const num = useNumber();
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const tags = useTags(workspaceId);
  const [draft, setDraft] = useState<Row[] | null>(null);
  const [saving, setSaving] = useState(false);
  const [problem, setProblem] = useState<'' | 'stale' | 'refused' | 'failed'>('');
  const [refusal, setRefusal] = useState('');
  const [saved, setSaved] = useState(false);
  const record = tags.data;
  const live = (record?.tags ?? []).filter(tag => !tag.removed).map(tag => rowOf({ id: tag.id, label: tag.label, meaning: tag.meaning }));
  const rows = draft ?? live;
  const change = (next: Row[]) => { setDraft(next); setSaved(false); setProblem(''); };
  const names = rows.map(row => row.label.trim().toLocaleLowerCase());
  const duplicate = names.some((name, index) => name !== '' && names.indexOf(name) !== index);
  const empty = rows.some(row => row.label.trim() === '');
  const unchanged = draft === null || (draft.length === live.length && draft.every((row, index) =>
    row.id === live[index]?.id && row.label.trim() === live[index]?.label && row.meaning.trim() === live[index]?.meaning));
  const suggestions = (record?.suggested ?? []).filter(item => !names.includes(item.label.toLocaleLowerCase()));

  async function save(current: ConversationTagsRecord) {
    setSaving(true); setProblem('');
    try {
      const next = await saveTags(workspaceId, current.revision, rows.map(row => ({ id: row.id, label: row.label.trim(), meaning: row.meaning.trim() })));
      cache.setQueryData(['conversation-tags', revision, workspaceId], next);
      setDraft(null); setSaved(true);
    } catch (reason) {
      if (reason instanceof ApiFixError && reason.status === 409) { setProblem('stale'); void tags.refetch(); }
      else if (reason instanceof ApiFixError && reason.status === 422) { setProblem('refused'); setRefusal(reason.message); }
      else setProblem('failed');
    } finally { setSaving(false); }
  }

  if (tags.isError && tags.error instanceof ApiFixError && tags.error.status === 403)
    return <p className="tag-settings-note" role="status">{t('tags.settings.ownerOnly')}</p>;
  if (tags.isError) return <ErrorState title={t('tags.settings.error')}><Button onClick={() => void tags.refetch()}>{t('tags.settings.retry')}</Button></ErrorState>;
  if (!record) return <Loader label={t('tags.settings.loading')} />;
  const liveIds = live.map(row => row.id);
  const behind = record.in_build != null && (record.in_build.length !== liveIds.length || record.in_build.some((id, index) => id !== liveIds[index]));

  return <section className="tag-settings" aria-labelledby="tag-settings-title">
    <div className="tag-settings-head">
      <h3 id="tag-settings-title"><Tag aria-hidden="true" strokeWidth={1.75} />{t('tags.settings.title')}</h3>
      <p className="tag-settings-note">{t('tags.settings.about')}</p>
    </div>
    <form className="tag-settings-form" onSubmit={event => { event.preventDefault(); if (!unchanged && !empty && !duplicate && !saving) void save(record); }}>
      {rows.length === 0 && <p className="tag-settings-empty">{t('tags.settings.empty')}</p>}
      <ol className="tag-settings-list" aria-label={t('tags.settings.title')}>{rows.map((row, index) =>
        <li key={row.key} className="tag-settings-row">
          <Field label={t('tags.settings.name', { n: num(index + 1) })} className="tag-settings-name">{id =>
            <input id={id} dir="auto" type="text" maxLength={LABEL_CHARS} value={row.label} required
              onChange={event => change(rows.map(item => item.key === row.key ? { ...item, label: oneLine(event.target.value) } : item))} />}</Field>
          <Field label={t('tags.settings.meaning')} className="tag-settings-meaning">{id =>
            <input id={id} dir="auto" type="text" maxLength={MEANING_CHARS} value={row.meaning} placeholder={t('tags.settings.meaningHint')}
              onChange={event => change(rows.map(item => item.key === row.key ? { ...item, meaning: oneLine(event.target.value) } : item))} />}</Field>
          <Button variant="quiet" className="tag-settings-remove" aria-label={t('tags.settings.remove', { name: row.label || num(index + 1) })}
            onClick={() => change(rows.filter(item => item.key !== row.key))}><Trash2 aria-hidden="true" strokeWidth={1.75} /></Button>
        </li>)}</ol>
      <div className="tag-settings-actions">
        <Button disabled={rows.length >= MAX_TAGS} onClick={() => change([...rows, rowOf({ label: '', meaning: '' })])}>
          <Plus aria-hidden="true" strokeWidth={1.75} />{t('tags.settings.add')}</Button>
        <Button type="submit" variant="primary" disabled={unchanged || empty || duplicate || saving} aria-busy={saving || undefined}>
          {t('tags.settings.save')}</Button>
      </div>
      {suggestions.length > 0 && <div className="tag-settings-suggest" role="group" aria-label={t('tags.settings.suggested')}>
        <span className="tag-settings-label">{t('tags.settings.suggested')}</span>
        {suggestions.map(item => <Button key={item.label} className="tag-settings-chip" disabled={rows.length >= MAX_TAGS}
          onClick={() => change([...rows, rowOf({ label: item.label, meaning: item.meaning })])}>
          <Plus aria-hidden="true" strokeWidth={1.75} /><span dir="auto">{item.label}</span></Button>)}
      </div>}
      {duplicate && <p role="alert" className="tag-settings-problem">{t('tags.settings.duplicate')}</p>}
      {problem === 'stale' && <p role="alert" className="tag-settings-problem">{t('tags.settings.stale')}</p>}
      {problem === 'refused' && <p role="alert" className="tag-settings-problem">{t('tags.settings.refused', { why: refusal })}</p>}
      {problem === 'failed' && <p role="alert" className="tag-settings-problem">{t('tags.settings.failed')}</p>}
      {saved && <p role="status" className="tag-settings-saved">{t('tags.settings.saved')}</p>}
      {behind && !saved && <p role="note" className="tag-settings-note">{t('tags.settings.nextVersion')}</p>}
    </form>
  </section>;
}
