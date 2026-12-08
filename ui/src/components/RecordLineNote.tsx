import { Check } from 'lucide-react';
import type { RecordLine } from '../api/designerClient';
import { useLanguage, useText, type MessageKey } from '../i18n';

/** Studio redesign slice 6: one record line in the conversation, made by the host from its own records (the person's Go live, a
 * switch, Stop, Start again, going back to a version, a reading of pages or a document) and never from anyone's words. A quiet line with
 * a tick, in the neutral text colour: a platform fact, not the designer's voice (iris) and not something to act on (teal). */
export function RecordLineNote({ line }: { line: RecordLine }) {
  const t = useText();
  const { language } = useLanguage();
  const reading = line.kind === 'pages_read' || line.kind === 'document_read';
  const key = (reading || line.version === null ? `record.${line.kind}` : `record.${line.kind}N`) as MessageKey;
  const words = t(key, { n: reading ? line.count ?? 0 : line.version ?? 0 });
  const when = new Date(line.at);
  return <p className="studio-record" role="note" aria-label={`${t('record.label')}: ${words}`}>
    <Check aria-hidden="true" strokeWidth={1.75} className="studio-record-tick" />
    <span>{words}</span>
    {!Number.isNaN(when.getTime()) && <time dateTime={line.at} className="nums">{when.toLocaleString(language === 'en' ? undefined : language, { dateStyle: 'medium', timeStyle: 'short' })}</time>}
  </p>;
}
