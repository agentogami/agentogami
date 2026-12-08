import { isolate, roleName } from './hostPhrases';
import { hasMessage, type MessageKey } from '../i18n';

type Say = (key: MessageKey, vars?: Record<string, string | number>) => string;

/** N5 (e2e lane A re-test): the review card's table named each setting by the designer's key ("budget_per_run",
 * "knowledge.client-knowledge"). A person reads a label. The keys are the ones the designer's batch writes
 * (agentogami/ext/brain/designer_ops.py, hosts/brain_designer_ops.py `_apply_one`): `purpose`, `models.<role>`,
 * `capabilities.<name>`, `tools.<module>`, `knowledge.<index>`, `mcp.<connection>` and the guardrail names. A name inside a key
 * (a role, a connection) is the designer's word and is shown as written; a key this build does not know is spoken
 * plainly ("Tone to keep" for `tone_to_keep`), never shown with its underscores. Advanced shows the key itself. */
const named = ['models', 'capabilities', 'tools', 'mcp'] as const;

export function settingLabel(setting: string, say: Say, set: (name: string) => string = name => name): string {
  const dot = setting.indexOf('.');
  const head = dot < 0 ? setting : setting.slice(0, dot);
  if (head === 'models' && dot > 0) return say('review.setting.models', { name: set(roleName(setting.slice(dot + 1), say)) });
  if (dot > 0 && (named as readonly string[]).includes(head)) return say(`review.setting.${head}` as MessageKey, { name: set(setting.slice(dot + 1)) });
  if (head === 'knowledge') return say('review.setting.knowledge');
  const key = `review.setting.${setting}`;
  if (dot < 0 && hasMessage(key)) return say(key);
  const plain = setting.replace(/[._-]+/g, ' ').trim();
  return plain ? plain[0].toUpperCase() + plain.slice(1) : setting;
}

/** The value column, in the person's language: the host's three fixed forms ("enabled", "removed", "reads: a, b") are translated
 * when the language is not English; any other value (a model, a number, the client's words) is shown as written. */
export function settingValue(value: string, say: Say, translated: boolean): string {
  if (!translated) return value;
  if (value === 'enabled') return say('review.value.enabled');
  if (value === 'removed') return say('review.value.removed');
  const reads = /^reads: ([\s\S]+)$/.exec(value);
  return reads ? say('review.value.reads', { names: isolate(reads[1]) }) : value;
}
