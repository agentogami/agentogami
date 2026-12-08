/** what one changed part of a rebuild looks like on the build card. Pure: no React, no I/O.
 *
 * A text (the instructions, the purpose) is compared by its pieces: each line, and inside a line each sentence, because the
 * instructions are often one long paragraph and a plain line diff would then show the whole text as removed and added. The diff is
 * the longest common subsequence of the pieces (a plain diff; no library). A list (knowledge, connections) is compared by its items,
 * and anything else is shown as from and to. */
export type ChangeValue = string | number | boolean | null | string[];
export type DiffPiece = { kind: 'same' | 'added' | 'removed'; text: string };
export type ChangeView =
  | { kind: 'text'; added: number; removed: number; pieces: DiffPiece[] }
  | { kind: 'list'; added: string[]; removed: string[] }
  | { kind: 'value'; from: string | null; to: string | null };

const SENTENCE_END = /(?<=[.!?؟。])\s+/u;

/** The pieces of a text: its lines, each split after the end of a sentence; blank pieces are left out. */
export function pieces(text: string): string[] {
  return text.split(/\r?\n/).flatMap(line => line.split(SENTENCE_END)).map(piece => piece.trim()).filter(piece => piece !== '');
}

/** The plain diff of two lists of pieces, in order: unchanged, removed (from `before`) and added (to `after`). */
export function diffPieces(before: string[], after: string[]): DiffPiece[] {
  const rows = before.length, columns = after.length;
  const longest: number[][] = Array.from({ length: rows + 1 }, () => new Array<number>(columns + 1).fill(0));
  for (let i = rows - 1; i >= 0; i--) {
    for (let j = columns - 1; j >= 0; j--) {
      longest[i][j] = before[i] === after[j] ? longest[i + 1][j + 1] + 1 : Math.max(longest[i + 1][j], longest[i][j + 1]);
    }
  }
  const found: DiffPiece[] = [];
  let i = 0, j = 0;
  while (i < rows && j < columns) {
    if (before[i] === after[j]) { found.push({ kind: 'same', text: before[i] }); i++; j++; }
    else if (longest[i + 1][j] >= longest[i][j + 1]) found.push({ kind: 'removed', text: before[i++] });
    else found.push({ kind: 'added', text: after[j++] });
  }
  while (i < rows) found.push({ kind: 'removed', text: before[i++] });
  while (j < columns) found.push({ kind: 'added', text: after[j++] });
  return found;
}

const shown = (value: ChangeValue): string | null =>
  value === null ? null : Array.isArray(value) ? value.join(', ') : String(value);

/** The view of one change ({field, from, to} of the build card's `changes`). */
export function changeView(from: ChangeValue, to: ChangeValue): ChangeView {
  if (Array.isArray(from) || Array.isArray(to)) {
    const before = Array.isArray(from) ? from : [], after = Array.isArray(to) ? to : [];
    return { kind: 'list', added: after.filter(item => !before.includes(item)), removed: before.filter(item => !after.includes(item)) };
  }
  if (typeof from === 'string' && typeof to === 'string' && (from.length > 80 || to.length > 80 || /\n/.test(from + to))) {
    const found = diffPieces(pieces(from), pieces(to));
    return { kind: 'text', pieces: found, added: found.filter(piece => piece.kind === 'added').length,
      removed: found.filter(piece => piece.kind === 'removed').length };
  }
  return { kind: 'value', from: shown(from), to: shown(to) };
}
