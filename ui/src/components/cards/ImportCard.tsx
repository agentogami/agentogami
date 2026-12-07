import { FileUp } from 'lucide-react';
import { useId, useRef, useState, type DragEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { RAISED_FILE_BYTES, importRaisedFile } from '../../api/conversationsClient';
import { ApiFixError } from '../../api/client';
import { previewRaisedFile } from '../../api/raisedFilePreview';
import { useDownloadView } from '../../hooks/useDownloadView';
import { useText } from '../../i18n';
import { useNumber } from '../hostPhrases';
import { Button, IconTile } from '../ui/primitives';
import './cards.css';

/** Studio redesign slice 11 (plan 1.1): "Import from your container". The client's own container never connects here: its
 * console exports a file of flagged answers, and the client brings it. Choosing or dropping the file only READS it in this browser and says
 * what it holds; nothing is sent. The file is added to this agent only by the person's click on "Add these answers", which sends the text
 * whole to the host (the host reads it whole or not at all, writes each line as a review item, and a line with the client's right answer
 * becomes a test at the next staging). Nothing here goes to the designer. The card shows only where the server offers "Run it
 * yourself": until the owner's go for production the switch stays off and the card is not shown. */
type State =
  | { kind: 'idle' }
  | { kind: 'read'; content: string; answers: number; withRight: number; error: string }
  | { kind: 'refused'; line: number } | { kind: 'refusedMany' } | { kind: 'refusedSize' }
  | { kind: 'busy' }
  | { kind: 'done'; imported: number; raised: number; already: number };

export function ImportCard({ workspaceId }: { workspaceId: string }) {
  const t = useText();
  const number = useNumber();
  const queries = useQueryClient();
  const download = useDownloadView(workspaceId);
  const input = useRef<HTMLInputElement>(null);
  const hintId = useId();
  const [state, setState] = useState<State>({ kind: 'idle' });
  const [over, setOver] = useState(false);
  if (!download.data?.configured) return null;   // off, unreadable or still loading: not shown as on

  /** Reading a file is not adding it: this only looks at the text. */
  async function choose(file: File | undefined) {
    if (!file) return;
    if (file.size > RAISED_FILE_BYTES) { setState({ kind: 'refusedSize' }); return; }
    const content = await file.text();
    const preview = previewRaisedFile(content);
    if (preview.kind === 'badLine') setState({ kind: 'refused', line: preview.line });
    else if (preview.kind === 'tooMany') setState({ kind: 'refusedMany' });
    else setState({ kind: 'read', content, answers: preview.answers, withRight: preview.withRight, error: '' });
  }
  /** The one place a file leaves this page: the person's click on the card's own button. */
  async function add(current: Extract<State, { kind: 'read' }>) {
    setState({ kind: 'busy' });
    try {
      const result = await importRaisedFile(workspaceId, current.content);
      if (result.kind === 'refused') { setState({ kind: 'refused', line: result.line }); return; }
      setState({ kind: 'done', ...result.imported });
      void queries.invalidateQueries({ queryKey: ['conversations'] });
      void queries.invalidateQueries({ queryKey: ['numbers'] });
    } catch (failed) {
      setState({ ...current, error: failed instanceof ApiFixError && failed.status === 403 ? t('conversations.raisedFile.staffOnly') : t('conversations.raisedFile.failed') });
    }
  }
  const drop = (event: DragEvent<HTMLDivElement>) => { event.preventDefault(); setOver(false); void choose(event.dataTransfer.files[0]); };
  const refusal = state.kind === 'refused' ? (state.line > 0 ? t('conversations.raisedFile.badLine', { line: number(state.line) }) : t('conversations.raisedFile.badFile'))
    : state.kind === 'refusedMany' ? t('container.import.tooMany') : state.kind === 'refusedSize' ? t('conversations.raisedFile.tooLarge')
    : state.kind === 'read' ? state.error : '';

  return <section className="talk-card import-card" aria-label={t('container.import.title')}>
    <header><IconTile icon={FileUp} /><div><h3>{t('container.import.title')}</h3><p className="talk-card-meta" id={hintId}>{t('container.import.intro')}</p></div></header>
    <div className={`import-card-drop${over ? ' is-over' : ''}`} onDragOver={event => { event.preventDefault(); setOver(true); }}
      onDragLeave={() => setOver(false)} onDrop={drop}>
      <span className="import-card-drop-text">{t('container.import.drop')}</span>
      <input ref={input} type="file" accept=".jsonl,.ndjson,application/x-ndjson,application/json,text/plain" hidden aria-label={t('container.import.file')}
        onChange={event => { void choose(event.target.files?.[0]); event.target.value = ''; }} />
      <Button aria-describedby={hintId} disabled={state.kind === 'busy'} onClick={() => input.current?.click()}>
        {t(state.kind === 'read' ? 'container.import.other' : 'conversations.raisedFile.choose')}</Button>
    </div>
    <p role="status" className="import-card-status">
      {state.kind === 'read' && <>{t('container.import.holds', { count: number(state.answers) })}<br />{t('container.import.holdsRight', { count: number(state.withRight) })}</>}
      {state.kind === 'busy' && t('conversations.raisedFile.busy')}
      {state.kind === 'done' && (state.imported === 0 && state.already > 0 ? t('conversations.raisedFile.already')
        : t('conversations.raisedFile.done', { imported: number(state.imported), raised: number(state.raised) }))}
    </p>
    {refusal && <p role="alert" className="talk-card-error">{refusal}</p>}
    {state.kind === 'read' && <div className="talk-card-actions">
      <Button variant="primary" onClick={() => void add(state)}>{t('container.import.add')}</Button>
      <span className="talk-card-meta">{t('container.import.addNote')}</span></div>}
  </section>;
}
