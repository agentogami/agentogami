/** N4 (e2e lane B re-run): what of a turn's text is still only live.
 *
 * A designer turn streams its text as deltas while it works; the host saves each model message of the turn as it ends (before a
 * tool runs, say). When the conversation is read again in the middle of the turn (the browser comes back online, the tab is
 * focused) the saved messages appear as cards, and the live card, which holds everything streamed so far, showed the same words a
 * second time ("...job.The long job is finished."). The deltas carry no message id, so the saved messages of THIS run, in order, are
 * taken off the front of the live text: what is left is the part that is not saved yet. A text that is exactly one saved message is
 * saved in full. Spaces around a message do not matter; nothing is ever taken out of the middle. */
export function unsavedText(live: string, saved: readonly string[]): string {
  if (saved.some(item => item === live)) return '';
  let rest = live;
  for (const item of saved) {
    const text = item.trim();
    if (text === '') continue;
    const head = rest.trimStart();
    if (head.startsWith(text)) rest = head.slice(text.length);
  }
  return rest.trim() === '' ? '' : rest;
}

/** Final end-to-end test, 2026-12-11: a designer reply's text before its tool call can be a working note to itself that names the call
 * ("Hand-off: call get_page_selection first."). The saved conversation leaves such a note out (`hosts/workspace_transcripts.py`,
 * `_operating_notes`), so the live card drops it too when that tool starts: `text` is everything streamed, `from` where the text of
 * the reply now calling `tool` began. Returns the text without the note, or null when the reply's text does not name the tool. */
export function withoutNote(text: string, from: number, tool: string): string | null {
  const segment = text.slice(from);
  if (segment.trim() === '' || tool === '') return null;
  const name = tool.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return new RegExp(`(?<![\\w.])${name}(?!\\w)`).test(segment) ? text.slice(0, from).trimEnd() : null;
}
