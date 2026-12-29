import type { LiveView } from '../api/goLiveClient';
import { useText, type MessageKey } from '../i18n';
import { isolate, useHostText } from './hostPhrases';

/** The causes a packaging refusal names (`LiveView.refusal_cause`); a cause Studio does not know is read as none. */
const CAUSES = ['model', 'connection', 'knowledge', 'skill', 'tool', 'package', 'document_changed', 'document_too_long'] as const;

/** Why a start or a Go live did not take. A packaging refusal is said by its cause code in the person's words, with what to do (a rebuild cannot make too-large knowledge smaller, so that cause says to remove documents instead) and, when
 * the version before still serves, that it does; the host's own diagnostic stays under Details. Any other reason is the host's own
 * sentence, in the person's language where Studio knows it. Never read from the reason's words. */
export function LiveReason({ view, role, className }: { view: LiveView; role?: 'alert' | 'status'; className?: string }) {
  const t = useText();
  const host = useHostText();
  if (!view.reason) return null;
  const cause = CAUSES.find(item => item === view.refusal_cause);
  const classes = (base: string) => className ? `${base} ${className}` : base;
  if (!cause) return <p role={role} dir="auto" className={classes('bidi-auto')}>{host.phrase(view.reason)}</p>;
  return <div role={role} className={classes('live-reason')} data-cause={cause}>
    <p dir="auto" className="bidi-auto">{t(`live.cause.${cause}` as MessageKey, { names: (view.refusal_documents ?? []).map(isolate).join(', ') })}{view.status === 'live' ? ` ${t('live.cause.kept')}` : ''}
      {/* what to do about a new file is said beside the button (`ReplacedDocuments`) */}
      {cause !== 'document_changed' && <> {t(cause === 'knowledge' ? 'live.cause.next.knowledge' : cause === 'document_too_long' ? 'live.cause.next.document' : 'live.cause.next')}</>}</p>
    <details className="ui-secondary"><summary>{t('live.cause.details')}</summary><p dir="auto" className="bidi-auto">{view.reason}</p></details>
  </div>;
}
