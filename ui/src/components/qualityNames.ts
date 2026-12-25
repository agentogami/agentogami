import { useMemo } from 'react';
import { hasMessage, useText, type MessageKey } from '../i18n';

/** Plain words for the Quality tab, shared by its Simple and Advanced halves. */
export const tileNames: Record<string, string> = { purpose: 'Purpose', knowledge: 'Knowledge', connections: 'Connections',
  actions: 'Actions', guardrails: 'Guardrails', model: 'Model', platform_safety: 'Safety checks' };
export const sourceNames: Record<string, string> = { client: 'Your questions', knowledge: 'From your knowledge',
  real_data: 'From your data', scenario: 'Scenarios', safety: 'Safety checks', feedback: 'From feedback',
  synthetic: 'Generated questions', client_request: 'From your words (our reading)' };
export const resultNames = { failed: 'Did not pass', indeterminate: 'Could not tell', invalid: 'Test problem' } as const;
export const expectedLead = { answer: 'Expected answer', criteria: 'The answer should', behavior: 'It should', unknown: 'Expected' } as const;
export const tileLabel = (key: string) => tileNames[key] ?? key;

/** The same words in the person's language (message keys `blueprint.tile.*`, `quality.source.*`, `quality.result.*`,
 * `quality.expected.*`; the English messages equal the constants above). A name this page does not know is shown as it came.
 * The Advanced half of the tab keeps using the English constants. */
export function useQualityNames() {
  const t = useText();
  return useMemo(() => {
    const word = (key: string, known: boolean, fallback: string) => known ? t(key as MessageKey) : fallback;
    return {
      // the platform's own safety checks belong to no part of the agent: their group has the name of their kind
      tile: (key: string) => key === 'platform_safety' ? t('quality.source.safety') : word(`blueprint.tile.${key}`, hasMessage(`blueprint.tile.${key}`), key),
      source: (key: string) => word(`quality.source.${key}`, hasMessage(`quality.source.${key}`), key),
      result: (key: keyof typeof resultNames) => t(`quality.result.${key}`),
      expected: (kind: keyof typeof expectedLead) => t(`quality.expected.${kind}`),
    };
  }, [t]);
}
