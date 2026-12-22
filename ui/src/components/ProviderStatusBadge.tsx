import type { ProvidersView } from '../api/providersClient';
import { useText } from '../i18n';
import { useNumber } from './hostPhrases';
import { Badge } from './ui/primitives';

/** The workspace's model status in one word: how many providers are connected, "Managed" when only the managed models serve it, or
 * "Setup needed" when nothing can run a model yet. */
export function useProviderStatus(view: ProvidersView): { text: string; tone: 'success' | 'warning' | 'brand' } {
  const t = useText();
  const num = useNumber();
  // a saved key that can no longer be opened (it must be entered again) runs nothing, so it is not counted
  const connected = view.providers.filter(card => card.status === 'connected' && !card.key_unreadable).length;
  // a self-hosted server whose chat models' key is not set needs setting up, whatever else is connected (the designer runs on it)
  const serverUnset = view.deployment_mode === 'self_hosted' && (view.server_keys ?? []).some(key => !key.set);
  if (view.configured_count === 0 || serverUnset) return { text: t('models.status.setup'), tone: 'warning' };
  if (connected > 0) return { text: t('models.status.connected', { n: num(connected) }), tone: 'success' };
  return { text: t(view.deployment_mode === 'cloud' ? 'models.status.managed' : 'models.status.server'), tone: 'brand' };
}

export function ProviderStatusBadge({ view }: { view: ProvidersView }) {
  const status = useProviderStatus(view);
  return <Badge tone={status.tone} mark={status.tone !== 'brand'}>{status.text}</Badge>;
}
