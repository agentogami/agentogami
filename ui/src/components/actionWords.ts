import { humanised } from './toolWords';

/** The platform ends the card of an action with the request itself (`Request: POST /v1/orders.`, agentogami/connector_recipes.py
 * `call_card`). A person reads the sentences; the request stands in the card's details. Only what ends the text counts, so a value that
 * reads the same stays among the values. */
export function requestOf(description: string): { said: string; request: string | null } {
  const match = /^([\s\S]*[^\s]) Request: ([^\n]+)\.$/.exec(description);
  return match ? { said: match[1], request: match[2] } : { said: description, request: null };
}

const NAME_CHARS = 140;
/** The action of a card by its plain name, for the one line after a decision: what stands before the values and before anything else the
 * card explains; null when the text has no such short name. */
export function actionName(description: string): string | null {
  const name = requestOf(description).said.split(/, with (?:no values\b|[^\s=][^=]{0,80}? = )/)[0]
    .replace(/: (?:GET|POST|PUT|PATCH|DELETE) \S+$/, '')           // a card written before the request had its own place
    .replace(/^((?:"[^"]*"|[^"])*?(?:[.!?\u3002]|\)))\s+\p{Lu}[\s\S]*$/u, '$1')   // the first sentence; a quoted one inside it does not end it
    .replace(/\s*\([^()]*\)\.?$/, '').replace(/[\s.\u3002]+$/u, '');
  return name && name.length <= NAME_CHARS ? name : null;
}

/** Each field's name in words (`post_id` is "post id"); two that read alike keep their own names. */
export function fieldWords(names: readonly string[]): (name: string) => string {
  const words = names.map(humanised);
  return name => words.filter(word => word === humanised(name)).length > 1 ? name : humanised(name);
}
