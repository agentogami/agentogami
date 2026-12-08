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

export function StreamingMarkdown({ text }: { text: string }) {
  return <div className="ui-markdown" dangerouslySetInnerHTML={{ __html: markdown.render(text) }} />;
}
