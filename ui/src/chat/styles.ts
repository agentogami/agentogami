// The chat's styles come from 05.23's tokens, not a copy of them: the token blocks are read from the brand package's tokens.css and
// the shared markdown and button rules from index.css, at build time. The widget lives in a shadow root on someone else's page, where no
// token is defined, so the same text is rewritten for `:host`.
import tokensCss from '@agentogami/brand/tokens.css?raw';
import indexCss from '../index.css?raw';
import bidiCss from './bidi.css?raw';
import chatCss from './chat.css?raw';
import { sharedRules } from './sharedRules';

const light = /:root\s*\{[^}]+\}/.exec(tokensCss)?.[0] ?? '';
const dark = /:root\[data-theme="dark"\]\s*\{[^}]+\}/.exec(tokensCss)?.[0] ?? '';
const shared = sharedRules(indexCss);

// The standalone page has no global stylesheet: the body takes the tokens too.
const pageBase = 'body { margin: 0; background: var(--background); color: var(--foreground); font-family: var(--font-sans); font-size: var(--text-sm); }';

export function pageStyles(): string {
  return `${light}\n${dark}\n${pageBase}\n${shared}\n${bidiCss}\n${chatCss}`;
}

export function widgetStyles(): string {
  const tokens = `${light.replace(/^:root/, ':host')}\n${dark.replace(/^:root\[data-theme="dark"\]/, ':host([data-theme="dark"])')}`;
  const host = ':host { all: initial; position: fixed; z-index: 2147483000; inset-block-end: 1rem; inset-inline-end: 1rem; font-family: var(--font-sans); }';
  return `${host}\n${tokens}\n${shared}\n${bidiCss}\n${chatCss}`;
}
