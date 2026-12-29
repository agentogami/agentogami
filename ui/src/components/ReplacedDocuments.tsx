import type { LiveView } from '../api/goLiveClient';
import { useText } from '../i18n';
import { isolate } from './hostPhrases';
import '../chat/bidi.css';

/** The line itself: which documents the agent always has in front of it have a new file. Empty when none was replaced. */
export function replacedLine(view: LiveView | undefined | null, t: ReturnType<typeof useText>): string {
  const names = (view?.changed_documents ?? []).map(item => isolate(item.name)).join(', ');
  return names && t('live.documents.new', { names });
}

/** Beside a button that starts the agent: which documents it always has in front of it have a new file, and that this start uses them. The
 * click then sends exactly these (`namedDocuments`), so a page that sends them shows this line; a refresh takes every new file. Nothing when
 * no such file was replaced. */
export function ReplacedDocuments({ view, className }: { view: LiveView | undefined | null; className?: string }) {
  const line = replacedLine(view, useText());
  if (!line) return null;
  return <p role="status" data-documents="new" dir="auto" className={className ? `bidi-auto ${className}` : 'bidi-auto'}>{line}</p>;
}
