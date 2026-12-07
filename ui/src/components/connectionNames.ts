/** Proof round 1, bug 7: a tool the designer wrote is a module named `agentogami_tool_<sha256>` (agentogami/custom_tools.py `module_name`);
 * its id means nothing to the person, so it is said in words, once, matched by that exact shape. Every other name is shown as given. */
const MADE_TOOL = /^agentogami_tool_[0-9a-f]{64}$/;
export function shownConnections(list: readonly string[], madeTool: string): string[] {
  return [...new Set(list.map(name => MADE_TOOL.test(name) ? madeTool : name))];
}
