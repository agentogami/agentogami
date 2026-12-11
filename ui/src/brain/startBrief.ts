/** What the person typed at Home, and the brief the brain wrote from it, for the agent a "Start building" card made. The designer's
 * first message is the brief (the host keeps it as the person's message), so Talk shows the person's own words as theirs and the brief
 * folded under a neutral label. Kept per agent in this browser, like the card's own record (`startedAgent`); a message that is not
 * this brief is always shown as written. */
const KEY = 'agentogami.startBrief.';
export type StartBrief = { brief: string; typed: string };

export function rememberBrief(workspaceId: string, value: StartBrief): void {
  try { localStorage.setItem(KEY + workspaceId, JSON.stringify({ brief: value.brief.slice(0, 20000), typed: value.typed.slice(0, 4000) })); } catch { /* optional */ }
}

export function recallBrief(workspaceId: string): StartBrief | null {
  try {
    const kept = JSON.parse(localStorage.getItem(KEY + workspaceId) ?? 'null') as Partial<StartBrief> | null;
    return kept && typeof kept.brief === 'string' && kept.brief.trim() && typeof kept.typed === 'string' ? { brief: kept.brief, typed: kept.typed } : null;
  } catch { return null; }
}

/** True when `text` is the brief this agent was started with (what the host saved as the person's first message). */
export const isBrief = (kept: StartBrief | null, text: string): boolean => kept !== null && text.trim() === kept.brief.trim();
