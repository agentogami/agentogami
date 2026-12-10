import type { ProvidersView } from '../api/providersClient';
import { useText } from '../i18n';
import { useNumber } from './hostPhrases';
import { Badge } from './ui/primitives';

/** The workspace's model status in one word: how many providers are connected, "Managed" when only the managed models serve it, or
 * "Setup needed" when nothing can run a model yet. */
export function useProviderStatus(view: ProvidersView): { text: string; tone: 'success' | 'warning' | 'brand' } {
  const t = useText();
  const num = useNumber();
  const connected = view.providers.filter(card => card.status === 'connected').length;
  if (view.configured_count === 0) return { text: t('models.status.setup'), tone: 'warning' };
  if (connected > 0) return { text: t('models.status.connected', { n: num(connected) }), tone: 'success' };
  return { text: t('models.status.managed'), tone: 'brand' };
}

export function ProviderStatusBadge({ view }: { view: ProvidersView }) {
  const status = useProviderStatus(view);
  return <Badge tone={status.tone} mark={status.tone !== 'brand'}>{status.text}</Badge>;
}
