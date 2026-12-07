import type { Page } from '@playwright/test';

/** Studio redesign slice 13, the sweep: what the agentogami-ui definition of done asks of a screen, measured on the page as it is drawn.
 * Each finding is one line a person can act on: where it is (a short path of the element) and what is wrong.
 * - sideways: the page scrolls sideways, or an element sticks out of the viewport without a scroll box of its own;
 * - direction: Persian words laid out left to right, Latin words whose full stop lands on the wrong side of a right-to-left line, or a date
 *   in Latin digits inside a Persian sentence (drawn backwards);
 * - cut: a sentence ended with "…" by the layout (a phone has no hover to read the rest);
 * - contrast: text below 4.5:1 (3:1 for large text) against what is under it, disabled controls left out (WCAG 1.4.3);
 * - motion: an animation still running on its own while the person asked for reduced motion;
 * - name: a button, link or field with no accessible name;
 * - focus: a positive tabindex (it breaks the reading order), or a focused element that is hidden or shows no focus ring. */
export type Finding = { kind: 'crash' | 'sideways' | 'direction' | 'cut' | 'contrast' | 'motion' | 'name' | 'focus'; where: string; what: string };

export async function audit(page: Page, { tabs = 30 }: { tabs?: number } = {}): Promise<Finding[]> {
  const found = await page.evaluate(() => {
    const out: { kind: string; where: string; what: string }[] = [];
    const where = (element: Element) => {
      const parts: string[] = [];
      for (let node: Element | null = element; node && node !== document.body && parts.length < 4; node = node.parentElement) {
        const cls = typeof node.className === 'string' ? node.className.trim().split(/\s+/).filter(name => name && !/^(fx|press|sheen|lift)$/.test(name)).slice(0, 2).join('.') : '';
        const label = node.getAttribute('aria-label');
        parts.unshift(node.tagName.toLowerCase() + (cls ? `.${cls}` : '') + (label ? `[${label.slice(0, 30)}]` : ''));
      }
      return parts.join(' > ');
    };
    const shown = (element: Element) => {
      const r = element.getBoundingClientRect();
      const style = getComputedStyle(element);
      return r.width > 0 && r.height > 0 && style.visibility !== 'hidden' && style.display !== 'none' && !element.closest('[hidden],[aria-hidden="true"],[inert]');
    };
    // ---- sideways
    const width = document.documentElement.clientWidth;
    if (document.documentElement.scrollWidth > width + 1) out.push({ kind: 'sideways', where: 'html', what: `the page is ${document.documentElement.scrollWidth} px wide on a ${width} px screen` });
    const clips = (element: Element) => {
      for (let box = element.parentElement; box && box !== document.documentElement; box = box.parentElement) {
        const x = getComputedStyle(box).overflowX;
        if (x === 'auto' || x === 'scroll' || x === 'hidden' || x === 'clip') return true;
      }
      return false;
    };
    let sticking = 0;
    for (const element of document.body.querySelectorAll('*')) {
      if (sticking >= 6 || !shown(element) || getComputedStyle(element).position === 'fixed') continue;
      const r = element.getBoundingClientRect();
      if ((r.right > width + 1 || r.left < -1) && !clips(element)) {
        out.push({ kind: 'sideways', where: where(element), what: `drawn from ${Math.round(r.left)} to ${Math.round(r.right)} px on a ${width} px screen` });
        sticking++;
      }
    }
    // ---- direction
    const persian = /[؀-ۿ]/;
    const latin = /[A-Za-z]/;
    // a full stop, a question mark or a bracket at either end of Latin words: in a right-to-left paragraph it is drawn on the wrong side
    const edge = /^[\s"'(\[{.,:;!?…-]|[.,:;!?…)\]}"'-]$/;
    if (document.documentElement.dir === 'rtl') {
      const seen = new Set<Element>();
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const parent = node.parentElement;
        const text = (node.textContent ?? '').trim();
        if (!parent || seen.has(parent) || !text || !shown(parent) || parent.closest('input, textarea, code, pre, kbd')) continue;
        seen.add(parent);
        // `unicode-bidi: plaintext` (chat/bidi.css) lets each paragraph take the direction of its own words, whatever `direction` says
        let plaintext = false;
        for (let node: Element | null = parent; node && !plaintext; node = node.parentElement) plaintext = getComputedStyle(node).unicodeBidi === 'plaintext';
        const direction = plaintext ? 'auto' : getComputedStyle(parent).direction;
        // a count standing alone in Latin digits on a Persian page (Studio's numbers use the page's digits; a client's own words are not counts)
        if (/^[0-9]+$/.test(text) && !parent.closest('code, pre, .font-mono, [translate="no"], [lang="en"], bdi'))
          out.push({ kind: 'direction', where: where(parent), what: `a count in Latin digits on a Persian page: "${text}"` });
        if (persian.test(text) && direction === 'ltr') out.push({ kind: 'direction', where: where(parent), what: `Persian laid out left to right: "${text.slice(0, 40)}"` });
        // Latin digits joined by "-" or "/" (a date) right after Persian words take the Persian order: 2026-11-23 is drawn 23-11-2026
        if (persian.test(text) && /[0-9]+[-/][0-9]+/.test(text.replace(/\u2066[^\u2069]*\u2069|\u2068[^\u2069]*\u2069/g, '')))
          out.push({ kind: 'direction', where: where(parent), what: `a date or number with "-" or "/" inside Persian words is drawn backwards: "${text.slice(0, 40)}"` });
        // the whole block of text decides: a Latin sentence that is one of several text pieces of a Persian line is part of that line
        const block = parent.closest('p, li, h1, h2, h3, h4, h5, h6, td, th, label, button, a, dd, dt, div') ?? parent;
        if (!persian.test(text) && latin.test(text) && edge.test(text) && direction === 'rtl' && !persian.test(block.textContent ?? ''))
          out.push({ kind: 'direction', where: where(parent), what: `Latin words in a right-to-left line, their punctuation drawn on the wrong side: "${text.slice(0, 40)}"` });
      }
    }
    // ---- cut: a sentence ended with "…" by the layout; a phone has no hover to read the rest
    let cut = 0;
    for (const element of document.body.querySelectorAll('*')) {
      // a preview whose whole text is one click away (data-preview: a section that opens to the full list) is not a cut sentence
      if (cut >= 6 || !shown(element) || element.closest('[data-preview]')) continue;
      const style = getComputedStyle(element);
      const clipped = (style.textOverflow === 'ellipsis' && element.scrollWidth > element.clientWidth + 1)
        || (style.webkitLineClamp !== 'none' && style.webkitLineClamp !== '' && element.scrollHeight > element.clientHeight + 1);
      if (clipped && (element.textContent ?? '').trim().split(/\s+/).length > 3) {
        out.push({ kind: 'cut', where: where(element), what: `the text is cut: "${(element.textContent ?? '').trim().slice(0, 50)}"` });
        cut++;
      }
    }
    // ---- contrast
    const canvas = document.createElement('canvas').getContext('2d', { willReadFrequently: true })!;
    const rgba = (color: string): [number, number, number, number] => {
      canvas.clearRect(0, 0, 1, 1); canvas.fillStyle = '#000'; canvas.fillStyle = color; canvas.fillRect(0, 0, 1, 1);
      const [r, g, b, a] = canvas.getImageData(0, 0, 1, 1).data; return [r, g, b, a / 255];
    };
    const over = (top: [number, number, number, number], under: [number, number, number]): [number, number, number] =>
      [0, 1, 2].map(i => top[i] * top[3] + under[i] * (1 - top[3])) as [number, number, number];
    const luminance = ([r, g, b]: [number, number, number]) => {
      const c = [r, g, b].map(v => { const s = v / 255; return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4; });
      return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
    };
    /** The colour under an element: its own and its ancestors' backgrounds, composited; null under an image or a gradient. */
    const backdrop = (element: Element): [number, number, number] | null => {
      const layers: [number, number, number, number][] = [];
      for (let node: Element | null = element; node; node = node.parentElement) {
        const style = getComputedStyle(node);
        if (style.backgroundImage !== 'none' && !style.backgroundImage.startsWith('url(')) return null;
        const color = rgba(style.backgroundColor);
        if (color[3] > 0) layers.push(color);
        if (color[3] >= 1) break;
      }
      let base: [number, number, number] = layers.length && layers.at(-1)![3] >= 1 ? layers.pop()!.slice(0, 3) as [number, number, number] : [255, 255, 255];
      for (const layer of layers.reverse()) base = over(layer, base);
      return base;
    };
    const checked = new Set<Element>();
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let low = 0;
    for (let node = walker.nextNode(); node && low < 12; node = walker.nextNode()) {
      const parent = node.parentElement;
      if (!parent || checked.has(parent) || !(node.textContent ?? '').trim() || !shown(parent)) continue;
      checked.add(parent);
      if (parent.closest(':disabled,[aria-disabled="true"]')) continue;
      const style = getComputedStyle(parent);
      if (style.opacity === '0' || parseFloat(style.fontSize) < 1) continue;
      const under = backdrop(parent);
      if (!under) continue;
      let opacity = 1;
      for (let node2: Element | null = parent; node2; node2 = node2.parentElement) opacity *= parseFloat(getComputedStyle(node2).opacity);
      const fg = rgba(style.color);
      const text = over([fg[0], fg[1], fg[2], fg[3] * opacity], under);
      const [a, b] = [luminance(text), luminance(under)];
      const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      const size = parseFloat(style.fontSize);
      const large = size >= 24 || (size >= 18.66 && Number(style.fontWeight) >= 700);
      if (ratio < (large ? 3 : 4.5) - 0.02) {
        out.push({ kind: 'contrast', where: where(parent), what: `${ratio.toFixed(2)}:1 for "${(node.textContent ?? '').trim().slice(0, 40)}"` });
        low++;
      }
    }
    // ---- motion
    for (const animation of document.getAnimations()) {
      const timing = animation.effect?.getComputedTiming();
      if (animation.playState !== 'running' || !timing) continue;
      const long = timing.iterations === Infinity || Number(timing.duration) * Number(timing.iterations) > 100;
      const target = (animation.effect as KeyframeEffect | null)?.target;
      if (long) out.push({ kind: 'motion', where: target ? where(target) : '?', what: `${(animation as CSSAnimation).animationName ?? 'an animation'} keeps running under reduced motion` });
    }
    // ---- names
    for (const element of document.querySelectorAll('button, a[href], [role="button"], input:not([type="hidden"]), textarea, select')) {
      if (!shown(element)) continue;
      const labelled = (element.getAttribute('aria-label') ?? '').trim() || element.getAttribute('aria-labelledby') || (element.getAttribute('title') ?? '').trim();
      const field = element.matches('input, textarea, select');
      const own = field ? ((element as HTMLInputElement).labels?.length ?? 0) > 0 || (element as HTMLInputElement).placeholder?.trim()
        : (element.textContent ?? '').trim() || element.querySelector('img[alt]:not([alt=""])');
      if (!labelled && !own) out.push({ kind: 'name', where: where(element), what: 'has no accessible name' });
    }
    for (const element of document.querySelectorAll('[tabindex]')) {
      if (Number(element.getAttribute('tabindex')) > 0) out.push({ kind: 'focus', where: where(element), what: `tabindex ${element.getAttribute('tabindex')} breaks the reading order` });
    }
    return out;
  });
  // ---- focus: the first stops of the tab order are on screen once focused, and show a ring
  await page.evaluate(() => { (document.activeElement as HTMLElement | null)?.blur(); window.scrollTo(0, 0); });
  const focusFindings: Finding[] = [];
  const visited = new Set<string>();
  for (let index = 0; index < tabs; index++) {
    await page.keyboard.press('Tab');
    const state = await page.evaluate(() => {
      const element = document.activeElement as HTMLElement | null;
      if (!element || element === document.body) return null;
      const r = element.getBoundingClientRect();
      const style = getComputedStyle(element);
      const ring = (style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) > 0) || style.boxShadow !== 'none'
        || (element.matches(':focus-visible') && getComputedStyle(element, '::after').boxShadow !== 'none');
      const path: string[] = [];
      for (let node: Element | null = element; node && node !== document.body && path.length < 3; node = node.parentElement) path.unshift(node.tagName.toLowerCase() + (typeof node.className === 'string' && node.className ? '.' + node.className.trim().split(/\s+/)[0] : ''));
      const name = (element.getAttribute('aria-label') ?? element.textContent ?? '').trim().slice(0, 30);
      return { key: path.join(' > ') + '|' + name, where: `${path.join(' > ')} "${name}"`, hidden: r.width === 0 || r.height === 0 || r.bottom < 0 || r.right < 0 || r.left > innerWidth,
        ring, inField: element.matches('input, textarea, select, [contenteditable="true"]') };
    });
    if (!state) break;
    if (visited.has(state.key)) break;
    visited.add(state.key);
    if (state.hidden) focusFindings.push({ kind: 'focus', where: state.where, what: 'takes focus while it is not on the screen' });
    else if (!state.ring && !state.inField) focusFindings.push({ kind: 'focus', where: state.where, what: 'shows no focus ring' });
  }
  return [...found as Finding[], ...focusFindings];
}
