// M6 / D19: Simple view never shows a raw model id such as "anthropic:claude-opus-4-6". A person reads "Claude Opus 5.5".
// Advanced uses it too (owner, 2026-11-06, the gateway's name is never shown to a customer). Pure functions, no React.

/** One model id in words. A `provider:` prefix and a `code/`-style path are dropped; `claude-opus|sonnet|haiku|fable-N-M` (with an
 * optional date suffix) becomes "Claude Opus N.M". Anything that is not a plain model id (a sentence, an address, a name with
 * spaces) is returned exactly as it came, and so is an id with nothing to strip that is not a Claude name. */
export function friendlyModel(id: string): string {
  const shape = /^(?:([A-Za-z0-9_.-]+):)?((?:[A-Za-z0-9_.-]+\/)*)([A-Za-z0-9_.-]+)$/.exec(id);
  if (!shape) return id;
  const [, provider, path, name] = shape;
  const claude = /^claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?$/i.exec(name);
  if (claude) return `Claude ${claude[1][0].toUpperCase()}${claude[1].slice(1).toLowerCase()} ${claude[2]}${claude[3] ? `.${claude[3]}` : ''}`;
  return provider || path ? name : id;
}

/** One line of the change list: a line a model change wrote (`main model: a -> b`) in words, saved before the host wrote words too. Anything
 * else is the person's or the brain's own text and comes back as it is. */
export function modelChangeInWords(what: string): string {
  return /^[\w.-]+ model: /.test(what) ? friendlyModelsIn(what) : what;
}

/** Every `provider:model` token inside a host sentence ("2 model roles · anthropic:claude-opus-4-6 · acme:gpt-x") in words.
 * Only for text that is known to list model ids (the Model tile): another sentence may use a colon for something else. */
export function friendlyModelsIn(text: string): string {
  return text.replace(/[A-Za-z0-9_.-]+:(?:[A-Za-z0-9_.-]+\/)*[A-Za-z0-9_.-]+/g, token => friendlyModel(token));
}
