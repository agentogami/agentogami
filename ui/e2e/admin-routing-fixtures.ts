// The model routing answer (hosts/admin_routing.py GET /api/admin/routing) the Operator area specs mock: the brain on a route saved
// here, built agents and summaries on the server file's chains, the judge and embeddings read-only. Neutral provider names only.
const link = (model: string, window: number, input: number, output: number, keyOk = true) => {
  const [provider, ...rest] = model.split(':');
  return { model, provider, name: rest.join(':'), window, max_output: 32000, input_usd_per_mtok: input, output_usd_per_mtok: output,
    key_ref: `${provider}_api_key`, key_ok: keyOk };
};
export const CHOICES = [
  { model: 'openai:gpt-fixture-large', provider: 'openai', name: 'gpt-fixture-large', window: 400000, max_output: 128000, input_usd_per_mtok: 2, output_usd_per_mtok: 10 },
  { model: 'anthropic:claude-fixture-strong', provider: 'anthropic', name: 'claude-fixture-strong', window: 200000, max_output: 64000, input_usd_per_mtok: 5, output_usd_per_mtok: 25 },
  { model: 'anthropic:claude-fixture-light', provider: 'anthropic', name: 'claude-fixture-light', window: 200000, max_output: 32000, input_usd_per_mtok: 1, output_usd_per_mtok: 5 },
  { model: 'openrouter:open-fixture-small', provider: 'openrouter', name: 'open-fixture-small', window: 128000, max_output: 16000, input_usd_per_mtok: 0.1, output_usd_per_mtok: 0.4 },
  { model: 'spare:spare-fixture-chat', provider: 'spare', name: 'spare-fixture-chat', window: 400000, max_output: 32000, input_usd_per_mtok: 1, output_usd_per_mtok: 4, key_ok: false },
].map(choice => ({ key_ok: true, ...choice }));

/** A save's warnings as the host gives them for a first model with no key: the model the role runs on until a key is set. */
export const keyWarnings = (roles: Record<string, Chain>) => Object.entries(roles).flatMap(([role, chain]) => {
  const models = [chain.model, ...chain.fallback];
  const ok = models.map(model => CHOICES.find(choice => choice.model === model)?.key_ok !== false);
  return !ok[0] && ok.includes(true) ? [{ where: `roles.${role}.model`, code: 'no_key', model: models[0], runs_on: models[ok.indexOf(true)] }] : [];
});
const byModel = (model: string) => { const found = CHOICES.find(choice => choice.model === model)!;
  return link(model, found.window, found.input_usd_per_mtok, found.output_usd_per_mtok, found.key_ok); };

export type Chain = { model: string; fallback: string[] };
export const FILE: Record<string, string[]> = {
  main: ['anthropic:claude-fixture-strong', 'openai:gpt-fixture-large'],
  client: ['anthropic:claude-fixture-light', 'openrouter:open-fixture-small'],
  summarizer: ['anthropic:claude-fixture-light'],
};

export function routingFixture(revision = 4, saved: Record<string, Chain> = { main: { model: 'openai:gpt-fixture-large', fallback: ['anthropic:claude-fixture-strong'] } },
  history: { revision: number; roles: Record<string, Chain>; note: string | null; updated_by: string; updated_at: string }[] = [
    { revision: 3, roles: { main: { model: 'anthropic:claude-fixture-strong', fallback: ['openai:gpt-fixture-large'] } }, note: 'Strong first', updated_by: 'owner', updated_at: '2026-12-01T18:02:00Z' },
    { revision: 2, roles: {}, note: null, updated_by: 'owner', updated_at: '2026-11-28T09:00:00Z' },
  ]) {
  const role = (name: string) => {
    const chain = saved[name] ? [saved[name].model, ...saved[name].fallback] : FILE[name];
    return { role: name, label: name, editable: true, source: saved[name] ? 'operator' : 'file', chain: chain.map(byModel), file_chain: FILE[name] };
  };
  return {
    revision, source: Object.keys(saved).length ? 'operator' : 'file', note: null, updated_by: 'owner', updated_at: '2026-12-02T10:14:00Z',
    roles: [role('main'), role('client'), role('summarizer'),
      { role: 'judge', label: 'judge', editable: false, reason: 'pinned_per_test_set', chain: [byModel('anthropic:claude-fixture-light')], file_chain: ['anthropic:claude-fixture-light'] },
      { role: 'embedding', label: 'embeddings', editable: false, reason: 'pinned_per_index',
        chain: [link('openrouter:embed-fixture-m3', 8192, 0.01, 0, false)], file_chain: ['openrouter:embed-fixture-m3'] }],
    choices: CHOICES, max_fallbacks: 2, accounts_own_brain_model: 1, history,
  };
}
