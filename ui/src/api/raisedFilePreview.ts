/** Slice 11: what a flagged-answers file holds, read in the browser before anything is sent. The host stays the judge of
 * the file (it reads it whole or not at all); this only lets the person see what they are about to add. A line is one JSON object in
 * the shape `agentogami.raised_answer` version 1 (`capabilities/quality/raised_file.py`). Nothing here sends or stores the text. */
export const RAISED_FORMAT = 'agentogami.raised_answer';
export const RAISED_MAX_LINES = 200;   // raised_file.MAX_ITEMS

export type RaisedPreview =
  | { kind: 'ok'; answers: number; withRight: number }
  | { kind: 'badLine'; line: number }     // line 1-based; 0 = the file holds no answers at all
  | { kind: 'tooMany' };

const filled = (value: unknown) => typeof value === 'string' && value.trim() !== '';

export function previewRaisedFile(content: string): RaisedPreview {
  const lines = content.split(/\r?\n/).map((text, index) => ({ text: text.trim(), line: index + 1 })).filter(item => item.text !== '');
  if (lines.length === 0) return { kind: 'badLine', line: 0 };
  if (lines.length > RAISED_MAX_LINES) return { kind: 'tooMany' };
  let withRight = 0;
  for (const { text, line } of lines) {
    let value: unknown;
    try { value = JSON.parse(text); } catch { return { kind: 'badLine', line }; }
    if (value === null || typeof value !== 'object' || Array.isArray(value)) return { kind: 'badLine', line };
    const item = value as Record<string, unknown>;
    if (item.format !== RAISED_FORMAT || item.version !== 1 || !filled(item.id) || !filled(item.question) || typeof item.answer !== 'string') return { kind: 'badLine', line };
    if (filled(item.right_answer)) withRight += 1;
  }
  return { kind: 'ok', answers: lines.length, withRight };
}
