import { Check, Paperclip } from 'lucide-react';
import { useQuery } from '@tanstack/react-query';
import { useEffect, useId, useRef, useState, type ClipboardEvent, type ReactNode } from 'react';
import { ApiFixError, attachmentLimits, getApiAuthRevision, uploadEachAttachment, type AttachmentCatalog } from '../api/client';
import { Button } from './ui/primitives';
import { useLanguage, useText } from '../i18n';
import { useHostText, useNumber } from './hostPhrases';

// Ported from hermes-agent@0a374d167 apps/desktop/src/app/chat/composer/large-paste.ts:
// LARGE_PASTE_ATTACHMENT_THRESHOLD / shouldConvertPasteToAttachment (MIT).
export const LARGE_PASTE_ATTACHMENT_THRESHOLD = 3_000;
const DEFAULT_MAX_FILES = 4; // total per message, including pending selections. An admin or a paid account gets 8 from the host (below).
const MAX_FILE_SIZE = 25 * 1024 * 1024; // reference uploads.py:MAX_FILE_SIZE.
const EXTENSIONS = /\.(txt|md|csv|json|pdf|docx)$/i;
export const ACCEPTED_FILES = '.txt,.md,.csv,.json,.pdf,.docx';
/** Why this file cannot be attached (its size or its type), as a message key that takes its `name`; '' when it can. */
export function fileRefusal(file: { name: string; size: number }): '' | 'attach.wrongType' | 'attach.tooBig' {
  return !EXTENSIONS.test(file.name) ? 'attach.wrongType' : file.size > MAX_FILE_SIZE ? 'attach.tooBig' : '';
}
/** Why these files cannot go with one message (their number, or a size or type the host refuses), as a message key; '' when they can. */
export function attachmentRefusal(files: readonly { name: string; size: number }[], held: number, max: number): '' | 'attach.tooMany' | 'attach.badFile' {
  if (files.length + held > max) return 'attach.tooMany';
  return files.some(file => fileRefusal(file)) ? 'attach.badFile' : '';
}
/** The name a large paste is attached under: it is the person's own words, never a document for the agent's knowledge. */
export const PASTED_NAME = 'Pasted content.txt';
/** `progress`: how much of the file's bytes the browser has sent (0 to 1). Undefined: the file is still waiting for its turn. 1: all sent, the host is preparing it. */
type Entry = { id: string; name: string; size?: number; catalog?: AttachmentCatalog; progress?: number };
/** `uploaded`: how many files of the batches that finished without a failure are in the draft (the "N files uploaded" line); 0 hides the line. */
type Draft = { binding: string; entries: Entry[]; uploaded: number };

/** The caller's own number of attachments (owner 2026-11-03: 8 for an admin or a paid account, 4 for everyone else). The server enforces it; this is
 * only so the hint and the checks show the same number. Until it is read, or if it cannot be, the default 4 stands: never a number the host did not give. */
export function useAttachmentLimit(authRevision: number, enabled = true): number {
  // staleTime 5 min and the 64 ceiling are NET-NEW (REFERENCE-PARAMETERS "Attachments"): a plan change shows within five minutes without a read on every
  // render; 64 is far above any number the host gives (8) and only refuses a nonsense value, which then never widens the default 4.
  const limits = useQuery({ queryKey: ['attachment-limits', authRevision], queryFn: ({ signal }) => attachmentLimits(signal),
    enabled, retry: false, staleTime: 5 * 60_000 });
  const given = limits.data?.max_files;
  return typeof given === 'number' && Number.isSafeInteger(given) && given >= DEFAULT_MAX_FILES && given <= 64 ? given : DEFAULT_MAX_FILES;
}

export function useAttachmentComposer(sessionId: string, authRevision: number, enabled = true) {
  const t = useText();
  const host = useHostText();
  const binding = JSON.stringify([sessionId, authRevision]);
  const live = useRef(binding); live.current = binding;
  const active = useRef(true);
  const pending = useRef(new Set<AbortController>());
  const state = useRef<Draft>({ binding, entries: [], uploaded: 0 });
  const [view, setView] = useState(state.current);
  const [error, setError] = useState('');
  const maxFiles = useAttachmentLimit(authRevision, enabled);
  if (state.current.binding !== binding) state.current = { binding, entries: [], uploaded: 0 };
  useEffect(() => {
    active.current = true; setError('');
    return () => { active.current = false; for (const controller of pending.current) controller.abort(); pending.current.clear(); };
  }, [binding]);
  const current = () => active.current && live.current === binding && authRevision === getApiAuthRevision();
  function update(entries: Entry[], uploaded = state.current.uploaded) {
    if (!current()) return;
    state.current = { binding, entries, uploaded }; setView(state.current);
  }
  async function add(chosen: File[]) {
    if (!enabled || !current() || !chosen.length) return;
    // A file already in the draft (same name and size, uploaded or on its way) is not added twice: picking the whole selection again after
    // one file failed only sends the one that is missing. A large paste is the person's own text each time, and always counts.
    const files = chosen.filter(file => file.name === PASTED_NAME || !state.current.entries.some(entry => entry.name === file.name && entry.size === file.size));
    if (!files.length) return;
    const refusal = attachmentRefusal(files, state.current.entries.length, maxFiles);
    if (refusal) { setError(t(refusal, { n: maxFiles })); return; }
    const staged: Entry[] = files.map(file => ({ id: crypto.randomUUID(), name: file.name, size: file.size }));
    update([...state.current.entries, ...staged]); setError('');
    const controller = new AbortController(); pending.current.add(controller);
    // One file per request (client.ts): each file succeeds or fails on its own. The ones that went up stay in the draft; a failed one is
    // removed and named (a single file's own message is shown as it is).
    const failures: string[] = [];
    try {
      // Session and bearer are captured at this call, never read after awaiting
      // another upload. Late replies cannot populate a different conversation.
      await uploadEachAttachment(sessionId, files, controller.signal, (position, result) => {
        if (!current()) return;
        if ('catalog' in result) {
          update(state.current.entries.map(entry => entry.id === staged[position].id ? { ...entry, catalog: result.catalog, progress: undefined } : entry));
          return;
        }
        update(state.current.entries.filter(entry => entry.id !== staged[position].id));
        const message = result.error instanceof ApiFixError ? result.error.message : t('attach.failed');
        failures.push(files.length > 1 ? t('attach.failedFile', { name: files[position].name, why: host.phrase(message) }) : message);
      }, { onProgress: (position, fraction) => {
        // Each file's own bar; a file that has already been answered keeps no bar.
        if (current()) update(state.current.entries.map(entry => entry.id === staged[position].id && !entry.catalog ? { ...entry, progress: fraction } : entry));
      } });
      // The line says the whole batch is in only when none of it failed; a failure is named below instead, and takes the line away.
      if (current()) {
        if (failures.length > 0) { setError(failures.join(' ')); update(state.current.entries, 0); }
        else update(state.current.entries, state.current.uploaded + files.length);
      }
    } catch {
      // cancelled: the draft this belonged to is gone (or is being replaced), nothing to show
    } finally { pending.current.delete(controller); }
  }
  const entries = view.binding === binding ? view.entries : [];
  return {
    entries, error, maxFiles, uploading: entries.some(entry => !entry.catalog), uploaded: view.binding === binding ? view.uploaded : 0, add,
    snapshot: () => {
      const selected = current() ? state.current.entries.filter(entry => entry.catalog) : [];
      // `files`: the attached FILES (not a large paste), the ones a design message may add to the agent's knowledge (Studio's tick).
      return { refs: selected.map(entry => entry.catalog!.artifact_ref), ids: selected.map(entry => entry.id), names: selected.map(entry => entry.catalog!.name),
        files: selected.filter(entry => entry.name !== PASTED_NAME).map(entry => ({ name: entry.catalog!.name, ref: entry.catalog!.artifact_ref })) };
    },
    remove: (id: string) => update(state.current.entries.filter(entry => entry.id !== id), 0),
    // Consume draft entry IDs, not deduplicated artifact refs: a later draft may
    // legitimately upload the same bytes/name and receive the very same ref.
    consume: (ids: readonly string[]) => update(state.current.entries.filter(entry => !ids.includes(entry.id)), 0),
    onPaste(event: ClipboardEvent<HTMLTextAreaElement>) {
      const text = event.clipboardData.getData('text/plain');
      if (text.length <= LARGE_PASTE_ATTACHMENT_THRESHOLD || event.clipboardData.files.length) return;
      event.preventDefault();
      if (!enabled || !current()) {
        setError(t('attach.pasteRefused'));
        return;
      }
      void add([new File([text], PASTED_NAME, { type: 'text/plain' })]);
    },
  };
}

function useCountFormat() {
  const { language } = useLanguage();
  // Token counts keep no thousands separator ("1250 tokens"), in the language's own digits.
  return (value: number) => new Intl.NumberFormat(language, { useGrouping: false }).format(value);
}

/** The brain composer's attach control: a paperclip icon button that sits in the message row. It is the same hidden file input
 * and the same state as the labelled button (`AttachmentComposer`); the limits text is its description (a tooltip, and read
 * after its name) instead of a line of its own. Agent page track, brief 2026-10-23, design C. */
export function AttachButton({ state, disabled = false }: { state: ReturnType<typeof useAttachmentComposer>; disabled?: boolean }) {
  const input = useRef<HTMLInputElement>(null);
  const t = useText();
  const hint = useId();
  return <>
    <input ref={input} type="file" multiple accept={ACCEPTED_FILES} aria-label="Choose attachment files" hidden
      onChange={event => { const files = Array.from(event.target.files || []); event.target.value = ''; void state.add(files); }} />
    <Button type="button" variant="quiet" className="attach-icon-button" disabled={disabled || state.uploading} aria-label={t('attach.button')} aria-describedby={hint}
      title={`${t('attach.button')}. ${t('attach.limits', { n: state.maxFiles })}`} onClick={() => input.current?.click()}><Paperclip aria-hidden="true" strokeWidth={1.75} /></Button>
    <span id={hint} hidden>{t('attach.limits', { n: state.maxFiles })}</span>
  </>;
}

/** What was attached and what went wrong, under the messages. With `compact` the choose button and the limits line are left out:
 * the paperclip in the message row (`AttachButton`) holds them. */
export function AttachmentComposer({ state, disabled = false, compact = false, extra }: {
  state: ReturnType<typeof useAttachmentComposer>; disabled?: boolean; compact?: boolean;
  /** Something that belongs under the attached list (Studio's "Add to my agent's knowledge" tick). */
  extra?: ReactNode;
}) {
  const input = useRef<HTMLInputElement>(null);
  const t = useText();
  const host = useHostText();
  const count = useCountFormat();
  const number = useNumber();
  const { language } = useLanguage();
  const percentOf = (fraction: number) => new Intl.NumberFormat(language, { style: 'percent', maximumFractionDigits: 0 }).format(fraction);
  if (compact && state.entries.length === 0 && !state.uploading && !state.error) return null;
  return <div aria-label="Message attachments" className="attachment-composer">
    {!compact && <>
      <input ref={input} type="file" multiple accept={ACCEPTED_FILES} aria-label="Choose attachment files" hidden
        onChange={event => { const files = Array.from(event.target.files || []); event.target.value = ''; void state.add(files); }} />
      <Button type="button" disabled={disabled} onClick={() => input.current?.click()}>{t('attach.button')}</Button>
      <p>{t('attach.limits', { n: state.maxFiles })}</p></>}
    {state.entries.length > 0 && <ul aria-label="Attached files">{state.entries.map(entry => {
      const phase = entry.catalog ? 'done' : entry.progress === undefined ? 'waiting' : entry.progress >= 1 ? 'preparing' : 'uploading';
      const percent = Math.round((entry.progress ?? 0) * 100);
      return <li key={entry.id} data-state={phase}>
        {entry.catalog ? <>
          <Check className="attach-done-mark" aria-hidden="true" strokeWidth={1.75} />
          <span dir="auto">{t('attach.entry', { name: entry.catalog.name, tokens: count(entry.catalog.tokens) })}</span>
          <Button type="button" aria-label={`Remove ${entry.catalog.name}`} onClick={() => state.remove(entry.id)}>{t('attach.remove')}</Button></>
          : <>
            <span dir="auto">{t(phase === 'preparing' ? 'attach.preparingName' : 'attach.uploadingName', { name: entry.name })}</span>
            <progress className="attach-progress" max={100} value={percent} aria-label={t('attach.progressLabel', { name: entry.name })} />
            {phase !== 'waiting' && <span aria-hidden="true" className="attach-percent">{percentOf(percent / 100)}</span>}</>}
      </li>;
    })}</ul>}
    {extra}
    {state.uploading && <p role="status">{t('attach.uploadingProgress', { done: number(state.entries.filter(entry => entry.catalog).length), n: number(state.entries.length) })}</p>}
    {!state.uploading && state.uploaded > 0 && state.entries.length > 0 && <p role="status" className="attach-batch-done">
      {t(state.uploaded === 1 ? 'attach.batchDoneOne' : 'attach.batchDone', { n: number(state.uploaded) })}</p>}
    {state.error && <p role="alert">{host.phrase(state.error)}</p>}
  </div>;
}
