/** P69: the column names in a CSV's header row, read in the browser so the person can tick the ones that stay internal.
 * It follows the host's reading (agentogami/capabilities/knowledge/ingest.py `_csv_delimiter`, `drop_internal_columns`): a
 * byte-order mark is dropped; the separator is the one of comma, semicolon and tab that gives the header most fields; a
 * quoted name may hold the separator; blank lines before the header are skipped. Only names are returned, never a value. */
function firstRow(text: string, delimiter: string): string[] {
  const cells: string[] = [];
  let cell = '', quoted = false;
  for (let at = 0; at < text.length; at++) {
    const char = text[at];
    if (quoted) {
      if (char !== '"') cell += char;
      else if (text[at + 1] === '"') { cell += '"'; at++; } else quoted = false;
    } else if (char === '"' && cell === '') quoted = true;
    else if (char === delimiter) { cells.push(cell); cell = ''; }
    else if (char === '\n' || char === '\r') {
      if (cells.length === 0 && cell.trim() === '') continue;        // a blank line before the header
      break;
    } else cell += char;
  }
  cells.push(cell);
  return cells;
}

export function csvHeader(text: string): string[] {
  const body = text.replace(/^﻿/, '');
  let best: string[] = [];
  for (const delimiter of [',', ';', '\t']) {
    const row = firstRow(body, delimiter);
    if (row.length > best.length) best = row;
  }
  return [...new Set(best.map(name => name.trim()).filter(name => name !== '' && name.length <= 200))];
}
