"""D-895: which parts of an unbuilt draft run in a try, which are left out, and which few still refuse it.

One answer for both tries (`try_draft`, hosts/draft_trial.py; `try_agent`, hosts/agent_trial.py), read from the draft's spec alone, so
the same spec gives the same list when it is opened, when the same call is answered again and when a lost answer is looked up.

* Runs: instructions, models, guardrails; the documents; a pure designed tool, in the confined runner; the code sandbox, in a fresh
  sidecar with no network; skills; memory, in the made-up world's own notes; email and hand-off, which reach nobody; in `try_agent`
  also the database reads, under its own rule (hosts/test_world.py `_try_read`).
* Left out (`left_out`): what would reach outside, change something or start another run. The draft keeps the tool; a call runs nothing
  (kernel/compose/left_out.py) and the try's result names the part.
* Refused (`refused_parts`): a part no designed agent has, or one the platform cannot read, so it cannot say what it would do."""
from __future__ import annotations

from dataclasses import dataclass

RUN = frozenset({'retrieval', 'email', 'handoff', 'memory', 'code_sandbox'})   # The capabilities a try runs
WEB_TOOLS = ('web_fetch', 'web_search')
SHOP_TOOLS = ('search_products', 'my_orders', 'get_order', 'get_customer', 'list_customers', 'update_order_status')
MEMORY_TOOLS = ('memory_read', 'memory_search', 'memory_write', 'memory_edit')
CONN, KEPT, TOOL, MCP = 'agentogami_conn_', 'agentogami_kept_', 'agentogami_tool_', 'agentogami_mcp_'

NOTE = ('These parts were left out of this try, so it shows nothing about them: never say they were tried or that they work. A call to '
        'one of their tools got a fixed answer that it does not run in a try.')
_REFUSED_WORDS = {'knowledge': 'reading new documents in', 'sql': 'a database'}


@dataclass(frozen=True)
class LeftOut:
    part: str
    reason: str
    tools: tuple[str, ...]

    def shown(self) -> dict:
        return {'part': self.part, 'reason': self.reason, 'tools': list(self.tools)}


def _bindings(modules, client_root):
    from agentogami.kernel.compose.tools import collect_bindings
    return collect_bindings(list(modules), _client_root=client_root) if modules else ()


def _unreadable(module, client_root) -> str | None:
    """Why this module cannot be read as what its name says it is, in words, or None."""
    if not module.startswith((CONN, KEPT, TOOL, MCP)):
        return 'a tool module the platform did not generate'
    words = ('a designed tool whose module could not be read' if module.startswith(TOOL) else 'a tool module that could not be read')
    if client_root is None:
        return words
    try:
        bindings = _bindings([module], client_root)
    except Exception:   # noqa: BLE001 - what cannot be read is not tried
        return words
    if module.startswith(TOOL) and any(getattr(tool.fn, '_agentogami_custom_tool', None) is None for tool in bindings):
        return 'a designed tool the platform cannot read'
    return None


def refused_parts(spec, client_root) -> list[str]:
    """The parts that still refuse the whole try, in words; [] for every draft the design tools can make."""
    from agentogami.kernel.compose.kept_queries import client_mcp_servers
    found = {words for module in spec.tools.modules if (words := _unreadable(module, client_root)) is not None}
    found |= {_REFUSED_WORDS.get(name, name) for name in set(spec.capabilities) - RUN - {'web', 'woocommerce', 'delegation'}}
    if spec.mcp and not found and set(spec.mcp) - set(client_mcp_servers(client_root, spec.tools.modules)):
        found.add('an MCP server the client did not connect')
    return sorted(found)


def left_out(spec, client_root, *, databases: bool = True) -> tuple[LeftOut, ...]:
    """The parts of `spec` a try does not run, in order of their names. `databases`: whether this try reads databases (`try_agent`)."""
    from agentogami.adapters.mcp.schema import mcp_prefixed_tool_name
    from agentogami.hosts.pure_tools import impurity
    found = []
    modules = [module for module in spec.tools.modules if module.startswith((CONN, TOOL)) or module.startswith(KEPT) and not databases]
    connector, queries = [], []
    for tool in _bindings(modules, client_root):
        declaration = getattr(tool.fn, '_agentogami_custom_tool', None)
        if getattr(tool.fn, '_agentogami_http_recipe', None) is not None:
            connector.append(tool.spec.name)
        elif declaration is None:
            queries.append(tool.spec.name)
        else:
            why = ('it changes things, and a try sends nothing' if declaration.get('effect') != 'read' else
                   'it reaches a host, and a try has no network' if declaration.get('egress') else
                   impurity({'side_effects': False, 'name': tool.spec.name}, declaration.get('code') or '', ''))
            if why is not None:
                found.append(LeftOut(f'the tool {tool.spec.name}', why, (tool.spec.name,)))
    if connector:
        found.append(LeftOut('a connector', "its calls reach the client's system with a stored key", tuple(sorted(connector))))
    if queries:
        found.append(LeftOut('the database reads', 'try_draft opens no database; try one query with try_named_query',
                             tuple(sorted(queries))))
    for server, binding in sorted(spec.mcp.items()):
        found.append(LeftOut(f'the MCP server {server}', "its calls reach the client's server with a stored key",
                             tuple(sorted(mcp_prefixed_tool_name(server, raw) for raw in binding.allow))))
    if 'web' in spec.capabilities:
        found.append(LeftOut('the web', 'a try has no network', WEB_TOOLS))
    if 'woocommerce' in spec.capabilities:
        found.append(LeftOut('the shop', 'a try has no shop connection', SHOP_TOOLS))
    if 'delegation' in spec.capabilities:
        found.append(LeftOut('helpers', 'a try is one run, and a helper would be a run of its own', ('delegate',)))
    if (spec.capabilities.get('memory') or {}).get('agent_notes'):
        found.append(LeftOut('memory with agent-wide notes', "a try has no reviewer for the agent's shared notes", MEMORY_TOOLS))
    return tuple(sorted(found, key=lambda item: item.part))


def composed(spec, parts):
    """`parts` as compose takes them (kernel/compose/left_out.LeftOutParts), or None when nothing is left out."""
    from agentogami.kernel.compose.left_out import LeftOutParts
    if not parts:
        return None
    names = {item.part for item in parts}
    capabilities = {name for name, part in (('web', 'the web'), ('woocommerce', 'the shop'), ('memory', 'memory with agent-wide notes'))
                    if part in names}
    return LeftOutParts(tools=names_of(parts), servers=frozenset(spec.mcp), capabilities=frozenset(capabilities),
                        helpers='helpers' in names)


def names_of(parts) -> frozenset[str]:
    return frozenset(tool for item in parts for tool in item.tools)
