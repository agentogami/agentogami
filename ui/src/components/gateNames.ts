import type { MessageKey } from '../i18n';

/** The one map from a go-live gate's key (agentogami/hosts/brain_designer.py: `GATES`, and the pseudo gate `full_test`) to its name in
 * words, in both languages (the messages `gate.name.<key>`). A key shown to a person always goes through `gateNames`, so a raw key never
 * reaches a button; a key this build has no name for reads as "some checks". scripts/gate-names.test.mjs fails for a host key without a name. */
export const gateNameKeys = {
  complete: 'gate.name.complete', safety: 'gate.name.safety', easy: 'gate.name.easy', overall: 'gate.name.overall',
  regressions: 'gate.name.regressions', untested: 'gate.name.untested', client_requests: 'gate.name.client_requests',
  grounding: 'gate.name.grounding',
  full_test: 'gate.name.full_test',
} as const satisfies Record<string, MessageKey>;

type Say = (key: MessageKey) => string;

/** The names of some gates as one phrase in the person's language ("easy questions and your own questions"). */
export function gateNames(keys: ReadonlyArray<string>, say: Say, language: string): string {
  const names = [...new Set(keys.map(key => Object.hasOwn(gateNameKeys, key) ? say(gateNameKeys[key as keyof typeof gateNameKeys]) : say('gate.name.other')))];
  return new Intl.ListFormat(language, { style: 'long', type: 'conjunction' }).format(names);
}
