import { useText } from '../i18n';
import { requestOf } from './actionWords';

/** The request behind an action's card, for the person who wants it: closed until they open it. Nothing when the card names none. */
export function RequestDetails({ description }: { description: string }) {
  const t = useText();
  const { request } = requestOf(description);
  return request === null ? null : <details className="approval-request"><summary>{t('approval.request.details')}</summary>
    <p className="break-words"><code translate="no" dir="ltr">{request}</code></p></details>;
}
