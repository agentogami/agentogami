// The served chat page and the widget reuse Studio's shared rules (.ui-markdown, .ui-button, .ui-secondary) from index.css. Each rule is
// copied whole, from its selector to its closing brace, so a rule written over several lines (design kit v2) never leaves an open brace
// that would swallow the chat's own stylesheet. Top-level rules only: a rule inside @media or @keyframes is not shared.
const shared = /^\.ui-(?:markdown|button|secondary)/;

export function sharedRules(css: string): string {
  const text = css.replace(/\/\*[\s\S]*?\*\//g, '');
  const rules: string[] = [];
  let depth = 0;
  let start = 0;
  for (let index = 0; index < text.length; index += 1) {
    const char = text[index];
    if (char === '{') depth += 1;
    else if (char === '}') {
      depth -= 1;
      if (depth === 0) {
        const rule = text.slice(start, index + 1).trim();
        if (shared.test(rule)) rules.push(rule);
        start = index + 1;
      }
    }
  }
  return rules.join('\n');
}
