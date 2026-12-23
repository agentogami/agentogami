/** A connection module's id (`agentogami_conn_`, `_mcp_`, `_kept_` or `_tool_` and a sha256) means nothing to the person, so it is never
 * shown as a name, matched by that exact shape. The host says what the person called each one (`connection_names`); a tool the Brain
 * wrote (agentogami/custom_tools.py `module_name`) is said in words; any other module the host did not name (an older card) is "a
 * connected service". Every other name is shown as given. */
const MADE_TOOL = /^agentogami_tool_[0-9a-f]{64}$/;
const MODULE = /^agentogami_(conn|mcp|kept)_[0-9a-f]{64}$/;
export type ConnectionWords = { madeTool: string; connected: string };
/** `id` keeps the module behind a shown name (a tooltip, for support); null for a name given as it is. */
export type ShownConnection = { name: string; id: string | null };

export function shownConnections(list: readonly string[], words: ConnectionWords, names: Readonly<Record<string, string>> = {}): ShownConnection[] {
  const shown = new Map<string, string | null>();
  for (const entry of list) {
    const given = Object.hasOwn(names, entry) ? names[entry] : null;
    const name = given ?? (MADE_TOOL.test(entry) ? words.madeTool : MODULE.test(entry) ? words.connected : entry);
    shown.set(name, name === entry ? shown.get(name) ?? null : entry);
  }
  return [...shown].map(([name, id]) => ({ name, id }));
}
