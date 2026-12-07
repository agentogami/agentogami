import { Fragment, type ReactNode } from 'react';

/** A translated sentence with some words left for elements ({reason}): the sentence keeps its own word order in every language. */
export function withParts(template: string, parts: Record<string, ReactNode>): ReactNode {
  return template.split(/\{(\w+)\}/).map((piece, index) => index % 2 === 0 ? piece : <Fragment key={index}>{parts[piece] ?? `{${piece}}`}</Fragment>);
}
