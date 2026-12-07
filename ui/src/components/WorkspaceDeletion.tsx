import { useEffect, useRef, useState } from 'react';
import { DeletionUnavailable, deleteWorkspace, previewDeletion } from '../api/workspaceDeletionClient';
import type { DeletionOutcome, DeletionPreview, DeletionReceipt, DeletionRefusal } from '../api/workspaceDeletionClient';
import { useScopeAttributes, useText } from '../i18n';
import type { MessageKey } from '../i18n';
import { Button, Card, Dialog, Loader } from './ui/primitives';
import './WorkspaceDeletion.css';

/**  S10. The owner's confirmation before an agent's workspace is erased.
 *
 * Shows what will be erased, what is kept because something else uses it, the older records that cannot be proved
 * the agent's, and every reason the deletion cannot start now (with the busy ids). The notice closes the page: copies
 * already exported or sent, and backups, are not erased, and usage records (amounts only) are kept. "Deleted" appears
 * only after the host answers `erased`; when something was kept it says not everything could be erased; a deletion
 * that stopped half way says so and offers to finish it. The words are in the Studio catalogue (en, fa); the notice
 * text is the host's (`ERASED_NOTICE`), pinned equal by a test. Mount it where the agent is managed:
 * `<WorkspaceDeletion workspaceId={workspaceId} onDeleted={() => navigate('/')} />`. */
const known = new Set(['runtime', 'dispatch', 'tasks', 'triggers', 'exec', 'knowledge', 'credentials', 'vault', 'context',
  'budget', 'events', 'policy', 'quality', 'ports', 'quiescence', 'authority']);

type Phase = 'closed' | 'loading' | 'failed' | 'unavailable' | 'ready' | 'deleting' | 'done';
type Say = (key: MessageKey, vars?: Record<string, string | number>) => string;

function Ids({ ids, say, kind }: { ids: string[]; say: Say; kind: 'deletion.showItems' | 'deletion.showBusy' | 'deletion.showResidue' }) {
  if (ids.length === 0) return null;
  return <details><summary>{say(kind, { count: ids.length })}</summary>
    <ul translate="no" dir="ltr">{ids.map(id => <li key={id}><code>{id}</code></li>)}</ul></details>;
}

function Listed({ title, intro, rows, className, say, label }: {
  title: string; intro: string; rows: Record<string, string[]>; className: string; say: Say; label: (name: string) => string;
}) {
  const names = Object.keys(rows).filter(name => rows[name].length > 0);
  if (names.length === 0) return null;
  return <section className={className} aria-label={title}><h3>{title}</h3><p>{intro}</p>
    <ul>{names.map(name => <li key={name}>{say('deletion.count', { label: label(name), count: rows[name].length })}
      <Ids ids={rows[name]} say={say} kind="deletion.showItems" /></li>)}</ul></section>;
}

function Blocked({ refusals, say, label }: { refusals: DeletionRefusal[]; say: Say; label: (name: string) => string }) {
  if (refusals.length === 0) return null;
  return <section className="workspace-deletion-blocked" aria-label={say('deletion.blocked.region')} role="alert">
    <h3>{say('deletion.blocked.title')}</h3>
    <ul>{refusals.map((refusal, index) => <li key={`${refusal.custodian}-${index}`}>
      <strong>{label(refusal.custodian)}</strong>: <span dir="auto">{refusal.reason}</span>
      {refusal.busy.length > 0 && <p>{say('deletion.busyCount', { count: refusal.busy.length })}</p>}
      <Ids ids={refusal.busy} say={say} kind="deletion.showBusy" />
      <Ids ids={refusal.residue} say={say} kind="deletion.showResidue" />
    </li>)}</ul></section>;
}

export function WorkspaceDeletion({ workspaceId, onDeleted }: { workspaceId: string; onDeleted: () => void }) {
  const say = useText();
  const scope = useScopeAttributes();
  const label = (name: string) => known.has(name) ? say(`deletion.custodian.${name}` as MessageKey) : name;
  const [phase, setPhase] = useState<Phase>('closed');
  const [preview, setPreview] = useState<DeletionPreview | null>(null);
  const [receipt, setReceipt] = useState<DeletionReceipt | null>(null);
  const [message, setMessage] = useState<MessageKey | ''>('');
  const abort = useRef<AbortController | null>(null);
  const inFlight = useRef(false);
  const opener = useRef<HTMLButtonElement>(null);
  useEffect(() => () => abort.current?.abort(), []);

  async function load() {
    abort.current?.abort();
    const controller = new AbortController();
    abort.current = controller;
    setPhase('loading'); setMessage('');
    try {
      const view = await previewDeletion(workspaceId, controller.signal);
      if (controller.signal.aborted) return;
      setPreview(view);
      if (view.state === 'erased') { setReceipt(null); setPhase('done'); } else setPhase('ready');
    } catch (reason) {
      if (controller.signal.aborted) return;
      setPhase(reason instanceof DeletionUnavailable ? 'unavailable' : 'failed');
    }
  }
  function open() { setReceipt(null); void load(); }
  function close() {
    if (inFlight.current) return;
    abort.current?.abort();
    const finished = phase === 'done';
    setPhase('closed');
    if (finished) onDeleted();
  }

  async function remove() {
    if (inFlight.current) return;
    inFlight.current = true; setPhase('deleting'); setMessage('');
    let outcome: DeletionOutcome;
    try { outcome = await deleteWorkspace(workspaceId); }
    catch { inFlight.current = false; setMessage('deletion.failedConfirm'); setPhase('ready'); return; }
    inFlight.current = false;
    if (outcome.kind === 'erased') { setReceipt(outcome.receipt); setPhase('done'); return; }
    if (outcome.kind === 'refused') {
      setPreview(current => current && { ...current, can_delete: false, refusals: outcome.refusals });
      setPhase('ready'); return;
    }
    if (outcome.kind === 'unfinished') {
      setMessage('deletion.unfinished');
      setPreview(current => current && { ...current, state: 'retiring', resumable: true, can_delete: true });
      setPhase('ready'); return;
    }
    if (outcome.kind === 'running') { setMessage('deletion.running'); setPhase('ready'); return; }
    if (outcome.kind === 'unavailable') { setPhase('unavailable'); return; }
    setMessage(outcome.status === 404 ? 'deletion.notFound' : 'deletion.denied'); setPhase('ready');
  }

  const resuming = preview?.state === 'retiring';
  const kept = receipt ? receipt.kept : preview?.kept ?? {};
  const complete = receipt ? receipt.complete : preview?.complete;
  const keptAny = Object.values(kept).some(ids => ids.length > 0);
  const done = phase === 'done';
  const title = done ? say('deletion.dialog.done') : resuming ? say('deletion.dialog.resume') : say('deletion.dialog.confirm');
  return <Card className="workspace-deletion" aria-label={say('deletion.title')} {...scope}>
    <h2>{say('deletion.title')}</h2>
    <p>{say('deletion.intro')}</p>
    <Button ref={opener} variant="danger" onClick={open}>{say('deletion.open')}</Button>
    <Dialog open={phase !== 'closed'} title={title} onClose={close} returnFocus={opener}>
      <div className="workspace-deletion-dialog" aria-busy={phase === 'loading' || phase === 'deleting'} {...scope}>
        {phase === 'loading' && <Loader label={say('deletion.loading')} />}
        {phase === 'failed' && <><p role="alert">{say('deletion.loadFailed')}</p>
          <div className="ui-actions"><Button onClick={close}>{say('deletion.close')}</Button>
            <Button variant="primary" onClick={open}>{say('deletion.tryAgain')}</Button></div></>}
        {phase === 'unavailable' && <><p role="alert">{say('deletion.unavailable')}</p>
          <div className="ui-actions"><Button onClick={close}>{say('deletion.close')}</Button></div></>}
        {(phase === 'ready' || phase === 'deleting' || done) && preview && <>
          {done
            ? <p role="status">{complete === false ? say('deletion.doneIncomplete') : keptAny ? say('deletion.doneKept') : say('deletion.done')}</p>
            : <>{resuming && <p>{say('deletion.resuming')}</p>}
              {Object.keys(preview.erase).length > 0 && <section aria-label={say('deletion.erase.title')}><h3>{say('deletion.erase.title')}</h3>
                <ul>{Object.entries(preview.erase).filter(([, counts]) => (counts.members ?? 0) > 0).map(([name, counts]) =>
                  <li key={name}>{say('deletion.count', { label: label(name), count: counts.members ?? 0 })}</li>)}</ul></section>}</>}
          {/* Before deleting, shared rows and legacy residue are different things; after, what the host kept is one list. */}
          <Listed title={done ? say('deletion.kept.neutralTitle') : say('deletion.kept.title')} className="workspace-deletion-kept"
            intro={done ? say('deletion.kept.neutralIntro') : say('deletion.kept.intro')} rows={kept} say={say} label={label} />
          {!done && <Listed title={say('deletion.residue.title')} className="workspace-deletion-kept"
            intro={say('deletion.residue.intro')} rows={preview.residue} say={say} label={label} />}
          {!done && <Blocked refusals={preview.refusals} say={say} label={label} />}
          <section className="workspace-deletion-notice" aria-label={say('deletion.notice.region')}><h3>{say('deletion.notice.region')}</h3>
            <p>{say('deletion.notice.text')}</p></section>
          {message && <p role="alert">{say(message)}</p>}
          <div className="ui-actions">
            {done ? <Button variant="primary" onClick={close}>{say('deletion.close')}</Button> : <>
              <Button disabled={phase === 'deleting'} onClick={close}>{say('deletion.cancel')}</Button>
              <Button variant="danger" data-dialog-autofocus disabled={phase === 'deleting' || !preview.can_delete}
                onClick={() => void remove()}>{phase === 'deleting' ? say('deletion.deleting') : resuming ? say('deletion.finish') : say('deletion.confirm')}</Button></>}
          </div>
        </>}
      </div>
    </Dialog>
  </Card>;
}
