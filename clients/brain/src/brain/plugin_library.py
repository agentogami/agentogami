"""(a design note: "a library of plugins, like a database
plugin ... he may need to use them. We don't put it at the beginning of the system prompt"): the plugin library of the lean
profile p14, read through `find_plugins`.

One list of every pre-built thing an agent can be given, made at the call from the catalogs the platform already has, so it is
never a second registry and never stale: the capability catalog (`agentogami.api.capability_catalog`, the one compose builds from,
with the module map's own one-liners, `brain.module_map.CAPABILITY_LINES`), the database kinds of the credential card
(`connection_destination.ConnectionNeed.kind`), the connectors this workspace staged (`design/connector-drafts.json`), the MCP
servers it connected and listed (`connector_drafts.staged_mcp_servers`) and the tools whose tests passed here (the engine's
`sandbox_tests_passed` events). Each entry says what it is for, what the client supplies, whether it reads or writes, the exact
lines that attach it in the agent folder, and what try_agent does with it. Pure: the destination reads the facts and hands them
in (`BrainDesignerDestination.plugins`).

Nothing here decides what an agent may have: attaching goes through `load_agent` and the batch path every design change takes,
and each refusal stays that path's own. The catalog line is short, as a skills listing is; a card is returned only when asked.
"""
from __future__ import annotations

import re

from brain.module_map import CAPABILITY_LINES, NOT_MODULES

# What each capability reads or writes and what the client supplies for it, by catalog id: words for the card, never a check
# (compose.validate and the batch path decide). tests/hosts/test_plugin_library.py fails when the catalog holds an id with no row,
# so a new capability is described when it lands; until then its card says its tools declare it.
CAPABILITY_USE = {
    'code_sandbox': ('reads: runs code on files offline', 'nothing; a staff (internal) agent only'),
    'deep_search': ('reads: the public web', 'nothing'),
    'delegation': ('reads: its sub-agents use the agent\'s own read tools', 'nothing'),
    'email': ('writes: each email waits for approval', 'an smtp card for the client\'s mail account (record_connection_need '
              'kind smtp), and the addresses or @domains it may write to'),
    'exec': ('reads and writes inside its own sandbox', 'nothing; internal agents only'),
    'handoff': ('writes: a conversation waits for staff in the Inbox', 'nothing'),
    'knowledge': ('reads: the documents listed for it', 'the client\'s documents or pages, read into this workspace'),
    'memory': ('reads and writes each signed-in person\'s own notes', 'nothing'),
    'tasks': ('reads and writes its own long work', 'nothing'),
    'trg': ('writes: schedules, each approved', 'nothing; internal agents only'),
    'ver': ('reads: fixed checks of task work', 'nothing'),
    'web': ('reads: public search and page reading', 'nothing'),
    'woocommerce': ('reads products and a signed-in customer\'s orders; one write, an order\'s status, each approved',
                    'this server\'s shop connection'),
}
# Not database kinds of the credential card (a web API's key, a bastion, a mail account): the rest of its kinds are databases
NOT_DATABASES = frozenset({'http', 'ssh', 'smtp'})
_SEARCH_NOTE = ('find_plugins with a name returns its card: what it does, what the client supplies, the lines that attach it '
                'in work/agent/ and what try_agent does with it. Words instead of a name return the cards that match.')
_TRIED = 'try_agent runs it; every write in a try is faked.'
_NOT_TRIED = ('try_agent runs the rest of the draft and leaves this part out ({why}); its result names it, and run_exam checks the '
              'built agent.')
MAX_CARDS = 8   # NET-NEW: the cards one search returns (a catalog of a few dozen entries; more is a vaguer query)


def _line(names):
    return CAPABILITY_LINES[names].split(': ', 1)[-1]


def _module(capability, names, tried, settings):
    effect, supply = CAPABILITY_USE.get(capability, ('as its tools declare', 'nothing'))
    if capability == 'knowledge':
        folder = 'In work/agent/agent.yaml:\nknowledge:\n  pinned: [<a short document, by its name>]\n  searched: [<a document or site>]'
        tries = 'try_agent runs it on the documents read into this workspace.'
    elif capability == 'delegation':
        folder = 'Sub-agents are not part of the agent folder in this profile: the draft keeps what it holds.'
        tries = _NOT_TRIED.format(why='a try runs no sub-agents')
    else:
        if settings:
            shown = ', '.join(f'{name}: <{name}>' for name in settings)
            folder = f'In work/agent/agent.yaml:\ncapabilities:\n  {capability}: {{{shown}}}'
        else:
            folder = f'In work/agent/agent.yaml:\ncapabilities: [{capability}]'
        tries = _TRIED if capability in tried else _NOT_TRIED.format(why=f'a try runs no {capability}')
    card = {'name': capability, 'kind': 'module', 'for': _line(names), 'effect': effect, 'client_supplies': supply,
            'folder': folder, 'try': tries}
    if settings:
        card['settings'] = settings
    return card


def _through(answers):
    """Of a connection's writes, the ones the client let through, in the words an entry adds ({tool: his answer or None})."""
    names = sorted(tool for tool, answer in answers.items() if (answer or {}).get('at_once') is True)
    return f' (except {", ".join(names)}: goes through, as the client said)' if names else ''


def library(*, catalog_ids, tried=frozenset(), database_kinds=(), connectors=None, mcp_listed=None, tools=None, shop=None,
            settings=None, new_connectors=False, new_mcp=False) -> list[dict]:
    """Every pre-built thing an agent can be given here, in catalog order: the modules (capabilities), the database kinds, this
    workspace's staged connectors, its listed MCP servers and its tested tools. `tried`: the capabilities try_agent runs;
    `connectors` {name: draft} of `design/connector-drafts.json`; `mcp_listed` {name: {'module', 'entries'}}; `tools` {name:
    {'module', 'version', 'purpose'}}; `shop` the deployment's (key ref, secret ref) of its WooCommerce connector, or None;
    `settings` (card only) {capability: {setting: words}} of the required settings of its config; `new_connectors` and
    `new_mcp`: whether this host can stage a new web API or MCP server from a plugin file (its stagers are bound)."""
    entries, ids = [], set(catalog_ids) - NOT_MODULES
    for names in sorted(CAPABILITY_LINES):
        present = [name for name in names if name in ids]
        if not present:
            continue
        name = 'knowledge' if 'knowledge' in names else present[0]
        entries.append(_module(name, names, tried, (settings or {}).get(name)))
        ids -= set(names)
    for name in sorted(ids):   # a capability the module map has no line for yet: listed by its id, its card says so
        entries.append({'name': name, 'kind': 'module', 'for': name, 'effect': 'as its tools declare', 'client_supplies':
                        'nothing', 'folder': f'In work/agent/agent.yaml:\ncapabilities: [{name}]',
                        'try': _TRIED if name in tried else _NOT_TRIED.format(why=f'a try runs no {name}')})
    for entry in entries:
        if entry['name'] == 'woocommerce':
            entry['client_supplies'] = ('the shop\'s consumer key and consumer secret, on two http cards with exactly the refs '
                                        f'{shop[0]} and {shop[1]} (record_connection_need kind http)' if shop else
                                        'nothing they can give here: this server has no shop connection, so the build refuses it')
    for kind in database_kinds:
        if kind in NOT_DATABASES:
            continue
        entries.append({'name': kind, 'kind': 'database', 'for': f'read the client\'s {kind} database: fixed named queries, '
                        'or free SQL over approved tables for a team agent', 'effect': 'reads',
                        'client_supplies': f'the login and the address on a {kind} card (record_connection_need kind {kind}), '
                                           'tested with test_connection',
                        'folder': 'work/agent/access.yaml:\nconnection: <the ref of the card>\nqueries:\n  <name>:\n    sql: '
                                  'SELECT ... WHERE week = %(week)s\n    parameters: {week: str}',
                        'try': 'try_agent runs its queries: real rows only on a login the client marked as theirs alone, '
                               'otherwise sample rows.'})
    if new_connectors:
        entries.append({'name': 'http_api', 'kind': 'connector', 'for': 'a new connector to the client\'s web API, made from its '
                        'OpenAPI 3 document or one curl command', 'effect': 'reads; writes only the operations named, each approved',
                        'client_supplies': 'the API\'s document, and its key on one http card per ref the load names '
                                           '(record_connection_need kind http)',
                        'folder': 'work/agent/plugins/<name>.yaml:\nopenapi: <name>.openapi.json   # a file beside it; or curl: '
                                  '<one curl command>\noperations: [<operation>]      # leave out for every read\nprobe: '
                                  '<a read with no argument, which tests the key>\nauth: {kind: header, header: X-Api-Key}   '
                                  '# only when the document does not say',
                        'try': _NOT_TRIED.format(why='its reads reach the client\'s API over the network')})
    if new_mcp:
        entries.append({'name': 'mcp_server', 'kind': 'mcp', 'for': 'a new connection to an MCP server the client runs or uses, '
                        'by its https address', 'effect': 'reads what the server marks read-only; every other tool asks the '
                        'client on each call', 'client_supplies': 'the server\'s key or a sign-in, on the http card the load names '
                        '(record_connection_need kind http); nothing for a public server without a login (auth: {kind: none})',
                        'folder': 'work/agent/plugins/<name>.yaml:\nmcp: https://<the server\'s address>\ntools: [<tool>]   '
                                  '# leave out for all; the load lists them once the key is entered\nauth: {kind: none}   '
                                  '# only for a server without a login',
                        'try': _NOT_TRIED.format(why='it reaches the client\'s server over the network')})
    for name, draft in sorted((connectors or {}).items()):
        staged = draft.get('staged') if isinstance(draft, dict) else None
        if not isinstance(staged, dict) or not isinstance(staged.get('module'), str):
            continue
        writes = [str(tool) for tool in staged.get('writes') or ()]
        refs = [str(ref) for ref in staged.get('refs') or ()]
        entries.append({'name': name, 'kind': 'connector', 'for': f'the client\'s web API at {(draft.get("spec") or {}).get("base_url") or "its address"}'
                        f', tools: {", ".join(map(str, staged.get("tools") or ())) or "none"}',
                        'effect': 'reads' + (f'; writes ({", ".join(writes)}), each approved' + _through(staged.get('runs') or {}) if writes else ''),
                        'client_supplies': ('the key on one http card per ref, with exactly the refs ' + ', '.join(refs)
                                            + ' (record_connection_need kind http)') if refs else 'nothing: the API takes no key',
                        'folder': f'In work/agent/agent.yaml:\nplugins: [{name}]',
                        'try': _NOT_TRIED.format(why='its reads reach the client\'s API over the network')})
    for name, server in sorted((mcp_listed or {}).items()):
        tools_of = server.get('entries') if isinstance(server, dict) else None
        if not isinstance(tools_of, dict):
            continue
        reads = sorted(tool for tool, entry in tools_of.items() if isinstance(entry, dict) and entry.get('effect') == 'read')
        writes = sorted(tool for tool in tools_of if tool not in reads)
        entries.append({'name': name, 'kind': 'mcp', 'for': 'the client\'s MCP server, tools: ' + ', '.join(sorted(tools_of)[:40]),
                        'effect': 'reads' + (f'; writes ({", ".join(writes[:40])}), each asks the client' + _through({tool: entry.get('runs')
                                    for tool, entry in tools_of.items() if isinstance(entry, dict)}) if writes else ''),
                        'client_supplies': 'its key or sign-in, already on its http card',
                        'folder': f'In work/agent/agent.yaml (tools: the ones the agent needs, or leave it out for all):\n'
                                  f'plugins:\n  {name}: {{tools: [{", ".join(reads[:3] or sorted(tools_of)[:3])}]}}',
                        'try': _NOT_TRIED.format(why='it reaches the client\'s server over the network')})
    for name, tool in sorted((tools or {}).items()):
        entries.append({'name': name, 'kind': 'tool', 'for': str(tool.get('purpose') or 'a tool you wrote and tested here')[:300],
                        'effect': 'reads: a pure calculation on its arguments', 'client_supplies': 'nothing',
                        'folder': f'Its files in work/agent/tools/ ({name}.py and {name}_test.py), or, without them, in '
                                  f'work/agent/agent.yaml:\nplugins: [{name}]',
                        'try': _TRIED})
    return entries


def catalog(entries) -> dict:
    """The listing: one short line per entry (its name, kind and what it is for), like a skills listing."""
    return {'ok': True, 'plugins': [f'{entry["name"]} ({entry["kind"]}): {entry["for"][:120]}' for entry in entries],
            'note': _SEARCH_NOTE}


def _words(text):
    return set(re.findall(r'[a-z0-9]+', str(text).casefold()))


def find(entries, query: str) -> dict:
    """The card of the entry named `query` exactly; otherwise the cards whose name, kind or purpose hold every word of it (at most
    MAX_CARDS); with none, the names to choose from. An empty query is the listing."""
    query = (query or '').strip()
    if not query:
        return catalog(entries)
    exact = [entry for entry in entries if entry['name'].casefold() == query.casefold()]
    if exact:
        return {'ok': True, 'cards': exact}
    wanted = _words(query)
    found = [entry for entry in entries if wanted and wanted <= _words(' '.join((entry['name'], entry['kind'], entry['for'],
                                                                                 entry['effect'])))]
    if not found:
        return {'ok': True, 'cards': [], 'note': f'No plugin matches {query[:80]!r}. The library holds: '
                + ', '.join(entry['name'] for entry in entries) + '. What none of them does, a tool you write in '
                'work/agent/tools/ can.'}
    return {'ok': True, 'cards': found[:MAX_CARDS], **({'more': len(found) - MAX_CARDS} if len(found) > MAX_CARDS else {})}
