import { useEffect, useId, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { answers } from '../api/goLiveClient';
import { ApiFixError, getApiAuthRevision, uploadSessionAttachments } from '../api/client';
import { useAttachmentLimit } from './AttachmentComposer';
import { readKnowledge, selectDocument, selectionRefused, selectRemoval } from '../api/knowledgeCardsClient';
import type { KnowledgeSource } from '../api/knowledgeCardsClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { IngestCards } from './IngestCards';
import { useLiveView } from './LivePanel';
import { KnowledgeSources } from './KnowledgeSources';
import { csvHeader } from './csvHeader';
import { replaceable, sameName } from './knowledgeReplace';
import { Button, Card } from './ui/primitives';
import { useText } from '../i18n';
import type { MessageKey } from '../i18n';
import { useHostText } from './hostPhrases';
import { useNumber } from './hostPhrases';
import './KnowledgeCard.css';
import '../chat/bidi.css';

const MAX_WRITING_POLLS = 60;   // NET-NEW: 60 polls of 2 s (two minutes) after a job ends while a summary is being written; then the card shows what the host says
const ASKED_FOR_MS = 120_000;   // NET-NEW: how long a removal handed to the designer is waited for before it can be asked again
type PendingDocument = { file: File; columns: string[]; same: KnowledgeSource[] };
type Failure = { name: string; message: string };
const ACCEPTED = /\.(txt|md|csv|pdf|docx)$/i;
const MAX_DOCUMENT_BYTES = 25 * 1024 * 1024;   // reference uploads.py:MAX_FILE_SIZE
export { sameName };

/** 05.38 /  (the documents and sources part). The client's upload is the approval for a document: the host issues a selection
 * for the designer's next run, and the designer reads exactly that document through the platform's tools. Choosing the pages of a
 * website is the page-choice card in the chat (05.59, `PageChoiceCard`), not here. `handOff` starts that designer run with a short
 * message and returns its run id; the selection is issued for it. */
export function KnowledgeCard({ workspaceId, sessionId, handOff, canHandOff, onStageToBrain, showReads = true }: {
  workspaceId: string; sessionId: string; handOff: (text: string, platformText?: string) => Promise<string>;
  /** Whether `handOff` would be taken now (the designer is not working). Asked BEFORE anything is uploaded, so a busy designer wastes no upload. */
  canHandOff?: () => boolean;
  /** Unified Upload-to-Brain: stages uploaded documents directly into the Talk to Brain chat composer (even while the Brain is busy). */
  onStageToBrain?: (files: File[]) => void;
  /** Each reading's own rows ("Knowledge read so far"). The Agent page shows them under Technical details instead. */
  showReads?: boolean;
}) {
  const t = useText();
  const host = useHostText();
  const num = useNumber();
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const queryKey = ['designer-knowledge', revision, workspaceId] as const;
  // Issue #80 gap 2: a customer agent that is live reads only the documents its live version lists (hosts/knowledge_scope.py), so a second
  // copy (Keep both) is a new source it does not read until a new version is put live. Said on the choice, so nobody picks it for a refresh.
  const served = useLiveView(workspaceId).data;
  const liveCustomer = served?.configured === true && answers(served) && served.audience === 'customer';
  // the live version is the current build (a Refresh is offered, in flight, or failed and offered again); false when a newer build is the target
  const canRefresh = served?.can_refresh === true || Boolean(served?.refresh);
  // P70: the sources whose removal the designer was asked for; they are polled for until they leave the list.
  const [asked, setAsked] = useState<ReadonlySet<string>>(new Set());
  // Issue #80 (review N3): the job turns `complete` BEFORE its summaries are written, so the list keeps looking, for a bounded time, while any
  // source's summary is still being written. The count starts again when none is AND whenever the set of sources being written changes, so a
  // batch of documents keeps being looked at until its last summary; 60 reads is the bound for one unchanged set.
  const writingSince = useRef<number | null>(null);   // the fetch count when this set of summaries was first seen being written
  const writingSet = useRef('');
  const knowledge = useQuery({ queryKey, retry: false, queryFn: ({ signal }) => readKnowledge(workspaceId, signal),
    refetchInterval: query => {
      const ids = (query.state.data?.sources ?? []).filter(source => source.summary?.state === 'writing').map(source => source.source_id).sort().join(',');
      if (ids === '') { writingSince.current = null; writingSet.current = ''; }
      else {
        if (ids !== writingSet.current) { writingSet.current = ids; writingSince.current = query.state.dataUpdateCount; }
        writingSince.current ??= query.state.dataUpdateCount;   // counted in finished reads, so a re-render never uses one up
        if (query.state.dataUpdateCount - writingSince.current < MAX_WRITING_POLLS) return 2000;
      }
      return query.state.data?.jobs.some(job => job.state === 'selected' || job.state === 'running')
        || query.state.data?.sources.some(source => asked.has(source.source_id)) ? 2000 : false;
    } });
  // P69/P70: a document that has columns to keep internal, or the same name as a source the agent has, waits here for the choice.
  const [pending, setPending] = useState<PendingDocument | null>(null);
  const [internal, setInternal] = useState<ReadonlySet<string>>(new Set());
  // Several files chosen at once: the ones with nothing to choose go up together (one hand-off); the ones that need a choice wait here,
  // each asked in turn, as a single file always was.
  const [waiting, setWaiting] = useState<File[]>([]);
  const [progress, setProgress] = useState<{ done: number; total: number } | null>(null);
  const [failures, setFailures] = useState<Failure[]>([]);
  const limit = useAttachmentLimit(revision);
  const noteId = useId();
  const liveNoteId = useId();
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [stagedNotice, setStagedNotice] = useState(false);
  const alive = useRef(true);
  const inFlight = useRef(false);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  // A source that has left the list is no longer waiting for its removal (a page read again later has the same id).
  useEffect(() => {
    const present = new Set(knowledge.data?.sources.map(source => source.source_id));
    setAsked(current => current.size === 0 || [...current].every(id => present.has(id)) ? current : new Set([...current].filter(id => present.has(id))));
  }, [knowledge.data]);

  if (knowledge.isError && knowledge.error instanceof ApiFixError && [403, 404].includes(knowledge.error.status)) return null;
  if (knowledge.isError) return <Card aria-label="Documents for your agent" className="knowledge-card">
    <p role="alert">{t('knowledge.unreadable')}</p><Button onClick={() => void knowledge.refetch()}>{t('knowledge.retry')}</Button></Card>;
  if (!knowledge.data) return null;
  const { index, jobs, available, sources, summary_offer: offer } = knowledge.data;
  if (!available) return showReads ? <IngestCards jobs={jobs} /> : null;

  async function run(name: string, work: () => Promise<void>, refused: MessageKey = 'knowledge.error.refused') {
    if (inFlight.current) return;
    const started = getApiAuthRevision();
    inFlight.current = true; setBusy(name); setError('');
    try { await work(); } catch (reason) {
      if (!alive.current || started !== getApiAuthRevision()) return;
      // D17: a 422 carries the host's own reason: shown as the host wrote it.
      if (reason instanceof ApiFixError && reason.status === 422 && reason.message && !/^HTTP \d+/.test(reason.message)) setError(reason.message);
      else if (selectionRefused(reason)) setError(t(refused));
      else setError(reason instanceof Error && reason.message ? reason.message : t('knowledge.error.generic'));
    } finally { inFlight.current = false; if (alive.current) setBusy(''); }
  }
  /** The upload is the approval for the document; P69 `internalColumns` and P70 `replaces` ride in the same selection. */
  async function addDocument(file: File, internalColumns: ReadonlyArray<string>, replaces?: string) {
    const [uploaded] = await uploadSessionAttachments(sessionId, [file], new AbortController().signal);
    const runId = await handOff(t('knowledge.handoff.document'));
    await selectDocument(index, runId, uploaded.artifact_ref, internalColumns, replaces);
    if (alive.current) { setPending(null); void cache.invalidateQueries({ queryKey }); }
  }
  const why = (reason: unknown) => reason instanceof ApiFixError && reason.status === 422 && reason.message && !/^HTTP \d+/.test(reason.message)
    ? reason.message : reason instanceof Error && reason.message ? reason.message : t('knowledge.error.generic');
  /** Several documents with nothing to choose: each goes up in turn (one upload at a time, "Uploading 3 of 8"), then ONE hand-off for all of
   * them, then one selection for each, with that run's id. A file that fails is named and the others still go. */
  async function addDocuments(files: File[]) {
    const gone: Failure[] = [], uploaded: { name: string; ref: string }[] = [];
    let last: unknown;
    const signal = new AbortController().signal;
    for (const [position, file] of files.entries()) {
      if (alive.current) setProgress({ done: position, total: files.length });
      try { const [catalog] = await uploadSessionAttachments(sessionId, [file], signal); uploaded.push({ name: file.name, ref: catalog.artifact_ref }); }
      catch (reason) { last = reason; gone.push({ name: file.name, message: why(reason) }); }
    }
    if (alive.current) setProgress({ done: files.length, total: files.length });
    try {
      if (uploaded.length > 0) {
        const runId = await handOff(uploaded.length === 1 ? t('knowledge.handoff.document') : t('knowledge.handoff.documents', { n: uploaded.length }));
        // All the selections in one round trip: the host issues each for that run, and a failed one is named while the others stand.
        const settled = await Promise.allSettled(uploaded.map(item => selectDocument(index, runId, item.ref, [], undefined)));
        settled.forEach((result, position) => {
          if (result.status === 'rejected') { last = result.reason; gone.push({ name: uploaded[position].name, message: why(result.reason) }); }
        });
      }
    } finally {
      // One file that failed is the person's single answer, said as before; several are listed, each by name.
      if (alive.current) { setFailures(files.length === 1 ? [] : gone); setProgress(null); void cache.invalidateQueries({ queryKey }); }
    }
    if (files.length === 1 && gone.length === 1) throw last;
  }
  /** What happens to the files the person chose: the ones that cannot be added are named; the ones with nothing to choose go together; a CSV
   * with columns, or a file with the name of one the agent already has, waits for its own choice (one at a time, as before). */
  const readDocuments = (chosen: File[]) => run('document', async () => {
    setFailures([]);
    setStagedNotice(false);
    if (chosen.length > limit) { setError(t('attach.tooMany', { n: limit })); return; }
    const allowedPattern = onStageToBrain ? /\.(txt|md|csv|json|pdf|docx)$/i : ACCEPTED;
    const bad = chosen.filter(file => !allowedPattern.test(file.name) || file.size > MAX_DOCUMENT_BYTES);
    if (bad.length > 0 && chosen.length === 1) throw new Error(t('knowledge.error.file'));
    const refused: Failure[] = bad.map(file => ({ name: file.name, message: t('knowledge.error.file') }));
    const valid = chosen.filter(file => !bad.includes(file));
    // Unified Upload-to-Brain: when the Brain is busy, never fail with "The designer is busy" — stage straight into the Talk to Brain queue.
    if (canHandOff && !canHandOff()) {
      if (onStageToBrain && valid.length > 0) {
        onStageToBrain(valid);
        if (refused.length > 0 && alive.current) setFailures(refused);
        if (alive.current) setStagedNotice(true);
        return;
      }
      setError(t('knowledge.error.designerBusy'));
      return;
    }
    const plain: File[] = [], choose: File[] = [];
    for (const file of valid) {
      const columns = /\.csv$/i.test(file.name) ? csvHeader(await file.slice(0, 64 * 1024).text()) : [];
      const same = replaceable(sources, index, file.name);
      (columns.length === 0 && same.length === 0 ? plain : choose).push(file);
    }
    setPending(null); setWaiting([]);
    if (plain.length > 0) {
      if (onStageToBrain) {
        onStageToBrain(plain);
        if (alive.current) setStagedNotice(true);
      } else {
        await addDocuments(plain);
      }
    }
    if (refused.length > 0 && alive.current) setFailures(current => [...refused, ...current]);
    if (choose.length > 0 && alive.current) await askNext(choose);
  });
  // The next file that needs a choice (its CSV columns, or replace or keep both) is shown; the rest wait their turn.
  async function askNext(files: File[]) {
    const [file, ...rest] = files;
    if (!file) { setPending(null); setWaiting([]); return; }
    const columns = /\.csv$/i.test(file.name) ? csvHeader(await file.slice(0, 64 * 1024).text()) : [];
    const same = replaceable(sources, index, file.name);
    if (alive.current) { setPending({ file, columns, same }); setInternal(new Set()); setWaiting(rest); }
  }
  const confirmDocument = (replaces?: string) => pending && run('document', async () => {
    // As for a fresh choice: if the designer became busy meanwhile, stage into Talk to Brain when unified, otherwise refuse cleanly.
    if (canHandOff && !canHandOff()) {
      if (onStageToBrain) {
        onStageToBrain([pending.file]);
        if (alive.current) { setPending(null); setStagedNotice(true); await askNext(waiting); }
        return;
      }
      setError(t('knowledge.error.designerBusy'));
      return;
    }
    await addDocument(pending.file, pending.columns.filter(column => internal.has(column)), replaces);
    if (alive.current) await askNext(waiting);
  }, 'knowledge.error.refusedFile');
  const skipDocument = () => { const rest = waiting; setPending(null); setWaiting([]); if (rest.length > 0) void run('document', () => askNext(rest)); };
  // P70: issued only from the confirmation on the source's own line; the designer deletes exactly this source.
  const removeSource = async (source: KnowledgeSource) => {
    let issued = false;
    await run('remove', async () => {
      const runId = await handOff(t('knowledge.handoff.remove', { name: source.source }));
      await selectRemoval(source.index || index, runId, source.source_id);   // a source of the legacy index is removed in that index
      issued = true;
      if (alive.current) { setAsked(current => new Set(current).add(source.source_id)); void cache.invalidateQueries({ queryKey }); }
      // If the designer has not removed it in two minutes, the line offers the removal again instead of waiting for ever.
      setTimeout(() => setAsked(current => { const next = new Set(current); next.delete(source.source_id); return next; }), ASKED_FOR_MS);
    }, 'knowledge.error.refusedFile');
    return issued;
  };
  /** the person's corrected text goes up as its own text file, then one hand-off and a selection that replaces exactly this source
   * (the replace path); the designer is told what it is told for any upload. Returns whether the selection was issued. */
  const correctSource = async (source: KnowledgeSource, text: string) => {
    let issued = false;
    await run('correct', async () => {
      if (canHandOff && !canHandOff()) { setError(t('knowledge.error.designerBusy')); return; }
      const file = new File([text], 'correction.md', { type: 'text/markdown' });
      const [uploaded] = await uploadSessionAttachments(sessionId, [file], new AbortController().signal);
      const runId = await handOff(t('knowledge.handoff.document'));
      await selectDocument(source.index || index, runId, uploaded.artifact_ref, [], source.source_id, true);
      issued = true;
      if (alive.current) void cache.invalidateQueries({ queryKey });
    }, 'knowledge.error.refusedFile');
    return issued;
  };
  return <>
    <Card aria-label="Documents for your agent" className="knowledge-card" aria-busy={busy !== ''}>
      <h2>{t('knowledge.docs.title')}</h2>
      {/* Issue #80,  (`rag-spec-pay`): what a new document costs, said BEFORE a file is chosen. */}
      {/* No offer at all (summaries are off on this deployment, the default): no sentence and no price. A price is shown only when there is one; a charged account with no price says it uses credits. */}
      {offer && <p dir="auto" className="bidi-auto knowledge-card-offer">{!offer.available ? t('knowledge.summary.none')
        : offer.credits !== null ? t('knowledge.summary.offer', { n: num(offer.credits) })
        : offer.charged === false ? t('knowledge.summary.offerFree') : t('knowledge.summary.offerUnpriced')}</p>}
      {liveCustomer && !pending && <p dir="auto" className="bidi-auto">{t('knowledge.live.cardAdd')}{canRefresh ? ` ${t('knowledge.live.cardReplace')}` : ''}</p>}
      <label>{t('knowledge.addDocument')}<input type="file" multiple accept=".txt,.md,.csv,.pdf,.docx" disabled={busy !== ''}
        onChange={event => { const files = Array.from(event.target.files ?? []); event.target.value = ''; if (files.length > 0) void readDocuments(files); }} /></label>
      {progress && <p role="status" aria-live="polite">{t('knowledge.progress', { done: num(Math.min(progress.done + 1, progress.total)), n: num(progress.total) })}</p>}
      {pending && <div role="group" aria-label="Add this document" className="knowledge-card-pending">
        <p dir="auto" className="bidi-auto"><strong translate="no">{t('knowledge.doc.title', { name: pending.file.name })}</strong></p>
        {pending.columns.length > 0 && <fieldset aria-describedby={noteId}>
          <legend>{t('knowledge.doc.columns')}</legend>
          <p id={noteId}>{t('knowledge.doc.columnsNote')}</p>
          <ul aria-label="Columns">{pending.columns.map(column => <li key={column}><label>
            <input type="checkbox" checked={internal.has(column)} disabled={busy !== ''}
              onChange={event => setInternal(current => { const next = new Set(current); if (event.target.checked) next.add(column); else next.delete(column); return next; })} />
            <span translate="no" dir="auto" className="bidi-auto">{column}</span>
          </label></li>)}</ul>
        </fieldset>}
        {pending.same.length === 1 && <p dir="auto" className="bidi-auto">{t('knowledge.doc.exists', { name: pending.file.name })}</p>}
        {pending.same.length > 1 && <p dir="auto" className="bidi-auto">{t('knowledge.doc.several', { n: num(pending.same.length), name: pending.file.name })}</p>}
        {liveCustomer && <p id={liveNoteId} dir="auto" className="bidi-auto">{pending.same.length === 1
          ? `${t('knowledge.doc.liveKeepBoth')} ${t(canRefresh ? 'knowledge.doc.liveReplace' : 'knowledge.doc.liveReplaceLater')}`
          : t('knowledge.doc.liveAdd')}</p>}
        <div className="knowledge-card-actions">
          {pending.same.length === 1 ? <>
            <Button variant="primary" disabled={busy !== ''} onClick={() => void confirmDocument(pending.same[0].source_id)}>{t('knowledge.doc.replace')}</Button>
            <Button disabled={busy !== ''} aria-describedby={liveCustomer ? liveNoteId : undefined} onClick={() => void confirmDocument()}>{t(liveCustomer ? 'knowledge.doc.keepBothLive' : 'knowledge.doc.keepBoth')}</Button></>
            : <Button variant="primary" disabled={busy !== ''} onClick={() => void confirmDocument()}>{t('knowledge.doc.add')}</Button>}
          <Button variant="quiet" disabled={busy !== ''} onClick={skipDocument}>{t('knowledge.doc.cancel')}</Button>
        </div>
      </div>}
      {pending && waiting.length > 0 && <p role="status">{t('knowledge.waiting', { n: num(waiting.length) })}</p>}
      {stagedNotice && <p role="status" dir="auto" className="bidi-auto">{t('knowledge.queuedInBrain')}</p>}
      {error && <p role="alert" dir="auto" className="bidi-auto">{host.phrase(error)}</p>}
      {failures.length > 0 && <div role="alert" className="knowledge-card-failures"><ul aria-label="Files not added">{failures.map(failure =>
        <li key={failure.name} dir="auto" className="bidi-auto">{t('knowledge.failed', { name: failure.name, why: host.phrase(failure.message) })}</li>)}</ul></div>}
    </Card>
    <KnowledgeSources sources={sources} asked={asked} busy={busy !== ''} onRemove={removeSource} live={liveCustomer}
      workspaceId={workspaceId} onCorrect={correctSource} />
    {showReads && <IngestCards jobs={jobs} />}
  </>;
}
