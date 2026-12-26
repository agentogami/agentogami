import MarkdownIt from 'markdown-it';

// Ported from openclaw@c074824a27c96d3983043f9eeb33823cd1772d8c
// ui/src/components/markdown-parser.ts:createMarkdownParser with changes.
//  / 05.23: accumulated text is parsed again on each streaming update.
// Owner policy: HTML is always text; only explicit web/mail links are active.
const markdown = new MarkdownIt({ html: false, breaks: true, linkify: false });
markdown.validateLink = href => /^(?:https?:\/\/|mailto:)/i.test(href);
// A rejected destination stays in the source because validateLink returns false;
// never drop its wrapper and silently discard the payload (OpenClaw's policy).
// Images remain visible text and cannot trigger an arbitrary remote request.
markdown.renderer.rules.image = (tokens, index) => {
  const token = tokens[index];
  const title = token.attrGet('title');
  return markdown.utils.escapeHtml(`![${token.content}](${token.attrGet('src') ?? ''}${title ? ` "${title}"` : ''})`);
};

/** `text` as it is drawn while more of it is still arriving: a bold marker not closed yet, or half of one at the very end, is held back, so
 * the two stars never show for the moment before the words turn bold. Stars inside code, or between letters and digits (`2**10`), stay. */
function holdOpenBold(text: string): string {
  if ((text.match(/^\s*(?:```|~~~)/gm)?.length ?? 0) % 2 === 1) return text;   // inside a code block that is still open
  const from = text.lastIndexOf('\n\n') + 1;   // bold does not run over an empty line: only the last block can still be open
  const word = (at: number) => /[A-Za-z0-9]/.test(text[at] ?? '');
  const marks = [...text.slice(from).matchAll(/`[^`]*(?:`|$)|\*\*/g)].filter(mark => mark[0] === '**'
    && !(word(from + mark.index - 1) && word(from + mark.index + 2)));
  const at = marks.length % 2 === 1 ? from + marks[marks.length - 1].index : -1;
  const open = at >= 0 && !/\s/.test(text[at + 2] ?? '');
  const held = open ? text.slice(0, at) + text.slice(at + 2) : text;
  // one star at the very end: the first half of a marker that opens, or of the one that closes the open bold
  return held.replace(open ? /(?<!\*)\*$/ : /(?<![^\s])\*$/, '');
}

export function StreamingMarkdown({ text, streaming = false }: { text: string; streaming?: boolean }) {
  return <div className="ui-markdown" dangerouslySetInnerHTML={{ __html: markdown.render(streaming ? holdOpenBold(text) : text) }} />;
}
