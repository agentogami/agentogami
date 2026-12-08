import { useText } from '../i18n';
import { Badge } from './ui/primitives';

/** D11 (e2e lane B, still seen in lane A's re-test): "Saved" says the turn's result was read back from the host's record.
 * Beside a finished answer it is good news (green). Beside a stopped turn it is a plain fact (neutral). A failed turn has
 * nothing to be pleased about: it carries no badge, only "Failed" and the way to try again. */
export function SavedBadge({ status }: { status: string }) {
  const t = useText();
  if (status === 'failed') return null;
  return <Badge mark tone={status === 'completed' ? 'success' : 'neutral'}>{t('run.saved')}</Badge>;
}
