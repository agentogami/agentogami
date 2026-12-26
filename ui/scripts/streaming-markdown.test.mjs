import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

// Test the real React component with the existing compiler and React runtime.
const directory = resolve(import.meta.dirname, '../.cache/markdown-ssr');
mkdirSync(directory, { recursive: true });
const compiled = resolve(directory, 'StreamingMarkdown.mjs');
writeFileSync(compiled, ts.transpileModule(readFileSync(resolve(import.meta.dirname,
  '../src/components/ui/StreamingMarkdown.tsx'), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
}).outputText);
after(() => rmSync(compiled));
const { StreamingMarkdown } = await import(pathToFileURL(compiled).href);
const render = text => renderToStaticMarkup(createElement(StreamingMarkdown, { text }));

test('T05.23 markdown renders accumulated partial and complete emphasis and fences', () => {
  assert.match(render('Start **hel'), /Start \*\*hel/);
  assert.match(render('Start **hello**'), /Start <strong>hello<\/strong>/);
  assert.match(render('```js\nconst x = "<safe>";'), /<pre><code class="language-js">const x = &quot;&lt;safe&gt;&quot;;/);
  assert.match(render('```js\nconst x = 1;\n```\n\nAfter'), /<\/code><\/pre>\s*<p>After<\/p>/);
});

test('T05.23 markdown preserves raw HTML and complete denied link payload as plain text', () => {
  const html = render('<script>alert("owned")</script> [click](javascript:alert(1))');
  assert.match(html, /&lt;script&gt;alert\(&quot;owned&quot;\)&lt;\/script&gt;/);
  assert.match(html, /\[click\]\(javascript:alert\(1\)\)/);
  assert.doesNotMatch(html, /<(?:script|a|img)\b/);
  for (const destination of ['JaVaScRiPt:alert(1)', 'jav&#x61;script:alert(1)', 'javascript&#58;alert(1)',
    'java&#9;script:alert(1)', 'java%73cript:alert(1)', '%6aavascript:alert(1)', 'java\tscript:alert(1)',
    'javascript%3Aalert(1)', 'data:text/html,owned', 'vbscript:owned', 'file:///private',
    '/relative', '../relative', '#section', '//example.com/path', 'https%3A//example.com']) {
    const result = render(`[payload](${destination})`);
    assert.doesNotMatch(result, /<a\b/, destination);
    assert.match(result, /payload/);
    assert.match(result, /(?:alert|owned|private|relative|section|example)/, destination);
  }
});

test('T05.23 markdown allows only explicit http https and mailto links and never fetches images', () => {
  for (const destination of ['http://example.com/a', 'https://example.com/a?x=1&y=2',
    'HTTPS://example.com/a', 'mailto:hello@example.com']) {
    assert.match(render(`[safe](${destination})`), /<a href="[^"]+">safe<\/a>/, destination);
  }
  for (const source of ['![portrait](https://example.com/track.png)', '![bad](data:image/png;base64,AAAA)',
    '<img src="https://example.com/track.png" onerror="alert(1)">']) {
    const html = render(source);
    assert.doesNotMatch(html, /<(?:img|a)\b/);
    assert.match(html, /(?:track\.png|data:image)/);
  }
});

// While an answer is still arriving, a bold marker that has not been closed yet was drawn as two stars for a moment.
test('a bold marker that is still open is not drawn while the text streams', () => {
  const live = text => renderToStaticMarkup(createElement(StreamingMarkdown, { text, streaming: true }));
  for (const text of ['Start **hel', 'Start **', 'Start *', 'Start **hello*', 'One\n\n- **Price', '**bold** and **mo', 'نتیجه: **خو', '结果是**重要']) {
    assert.doesNotMatch(live(text), /\*/, JSON.stringify(text));
  }
  assert.match(live('Start **hel'), /Start hel/);
  assert.match(live('Start **hello**'), /Start <strong>hello<\/strong>/);
  assert.match(live('**bold** and **mo'), /<strong>bold<\/strong> and mo/);
  // stars that are no open marker stay: a code block or code words hold them as text, and a power or a lone star in a sentence is the author's
  assert.match(live('```py\nx = 2 **'), /x = 2 \*\*/);
  assert.match(live('Use `**` for bold'), /<code>\*\*<\/code>/);
  assert.match(live('2**10 is 1024'), /2\*\*10/);
  assert.match(live('a * b'), /a \* b/);
  // a finished text is drawn as written
  assert.match(render('Start **hel'), /Start \*\*hel/);
});
