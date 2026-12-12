import { useQuery } from '@tanstack/react-query';
import { billingModeOf, providerKeys, providersClient, type CatalogModel, type ProvidersView } from '../api/providersClient';
import { useApiAuthRevision } from './useApiAuthRevision';
import { useAuth } from './useAuth';

/** The workspace's providers (`null` on a host without the routes). Off until the sign-in is known; no retry, so a host without
 * the feature, or a person who may not read it, hides the surfaces at once. */
export function useProvidersView(enabled = true) {
  const revision = useApiAuthRevision();
  const auth = useAuth();
  return useQuery({ queryKey: providerKeys.view(revision), enabled: enabled && auth.loaded && (!auth.google || auth.signedIn),
    retry: false, staleTime: 30_000, queryFn: ({ signal }) => providersClient.read(signal) });
}

/** The model catalog with each model's capabilities (`null` on a host without the routes). */
export function useModelCatalog(enabled = true) {
  const revision = useApiAuthRevision();
  const auth = useAuth();
  return useQuery({ queryKey: providerKeys.catalog(revision), enabled: enabled && auth.loaded && (!auth.google || auth.signedIn),
    retry: false, staleTime: 5 * 60_000, queryFn: ({ signal }) => providersClient.catalog(signal) });
}

/** True when a model's provider can run on this workspace now: the managed models when the host serves them, a local server on a
 * self-hosted install once the Local tab connected it (the host refuses any other), or a provider whose key is connected (and
 * allowed by the plan). */
export function canUse(model: Pick<CatalogModel, 'provider'>, view: ProvidersView): boolean {
  const mode = billingModeOf(model.provider);
  if (mode === 'managed') return view.managed_ready;
  const connected = view.providers.some(card => card.id === model.provider && card.status === 'connected');
  if (mode === 'local') return view.deployment_mode === 'self_hosted' && connected;
  return view.byok_allowed && connected;
}

/** The models a select offers: the usable ones, plus the one now chosen even when it is not usable or not in the catalog (so a saved
 * choice is never silently replaced). */
export function modelChoices(models: CatalogModel[], view: ProvidersView, current: string | null | undefined): CatalogModel[] {
  const usable = models.filter(model => canUse(model, view) && servedHere(model, view));
  return current && !usable.some(model => model.id === current) ? [...models.filter(model => model.id === current), ...usable] : usable;
}

/** False for a managed model this deployment does not serve (a host that lists what it serves); any other model is up to `canUse`. */
export function servedHere(model: Pick<CatalogModel, 'id' | 'provider'>, view: ProvidersView): boolean {
  return billingModeOf(model.provider) !== 'managed' || !view.served || view.served.llm.includes(model.id);
}

/** A provider's name as the host gives it; the managed models have no card. */
export function providerName(id: string, view: ProvidersView | null | undefined, managed: string): string {
  if (id === 'managed') return managed;
  return view?.providers.find(card => card.id === id)?.name ?? id;
}
