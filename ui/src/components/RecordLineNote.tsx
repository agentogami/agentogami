import { Check, CircleAlert } from 'lucide-react';
import type { RecordLine } from '../api/designerClient';
import { restLine } from './gradedCounts';
import { useNumber } from './hostPhrases';
import { useLanguage, useText, type MessageKey } from '../i18n';

/** Studio redesign slice 6: one record line in the conversation, made by the host from its own records (the person's Go live, a
 * switch, Stop, Start again, Refresh, going back to a version, one of these that did not go through, a reading of pages or a document, a self-test the platform started, a finished one) and never from anyone's
 * words. A quiet line with a tick, in the neutral text colour: a platform fact, not the designer's voice (iris) and not something to
 * act on (teal). */
export function RecordLineNote({ line }: { line: RecordLine }) {
  const t = useText();
  const num = useNumber();
  const { language } = useLanguage();
  const failed = line.kind.endsWith('_failed');
  const Mark = failed ? CircleAlert : Check;
  const reading = line.kind === 'pages_read' || line.kind === 'document_read';
  // a finished self-test: the engine's own counts, or no counts when no question was graded (never "0 of N passed"); a question that
  // was not graded, or could not run, is counted apart, as the header does, never as one that did not pass
  const words = line.kind === 'self_test'
    ? line.count === null || line.of === null ? t('record.self_test')
      : line.graded !== null && line.graded < line.of ? `${t('record.self_testGraded', { passed: line.count, graded: line.graded })} · ${restLine(t, num, line.of - line.graded - line.untested, line.untested)}`
        : t('record.self_testOf', { n: line.count, of: line.of })
    : line.live && line.version !== null ? t('record.restoreLiveN', { n: line.version })
    : failed ? t((line.serving != null && line.kind !== 'stop_failed' && line.kind !== 'start_failed' ? `record.${line.kind}Kept`
      : line.kind === 'live_failed' && line.version !== null ? 'record.live_failedN' : `record.${line.kind}`) as MessageKey, { n: num(line.version ?? 0), m: num(line.serving ?? line.version ?? 0) })
    : t((reading || line.version === null ? `record.${line.kind}` : `record.${line.kind}N`) as MessageKey,
      { n: reading ? line.count ?? 0 : line.version ?? 0 });
  const when = new Date(line.at);
  return <p className="studio-record" role="note" aria-label={`${t('record.label')}: ${words}`}>
    <Mark aria-hidden="true" strokeWidth={1.75} className="studio-record-tick" />
    <span>{words}</span>
    {!Number.isNaN(when.getTime()) && <time dateTime={line.at} className="nums">{when.toLocaleString(language === 'en' ? undefined : language, { dateStyle: 'medium', timeStyle: 'short' })}</time>}
  </p>;
}
