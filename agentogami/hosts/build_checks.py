"""Verify before you add: a build adds only what was tried.

`brain.build_agent` (hosts/buildspec_destination `_KernelBuildDestination.preconditions`) reads, for every named query, connector
operation and custom tool of the draft it would build, the workspace's trial receipts (hosts/trial_receipts, written by the host
from what ran: never from what the model says) and refuses the build, before any operation, approval card or build exists, while
one of them has no passing receipt on the SAME content hash. The hash binds what was tried (invariant 3): an edit after the try
is another hash, so it needs a new try. The refusal names each untried part and the exact tool to try it with, so one try per
part is enough to pass (`untried_refusal`).

What counts as checked:

* a named query: a `named_query` receipt `passed` (rows read) or `cannot_run_here` (every check passed; a shared database is
  read only after the client's review), on `trial_receipts.named_query_hash` of the staged declaration (`query_args`);
* a connector READ: a `connector_read` receipt `passed` (or `cannot_run_here`) on its module, recipe version and operation;
* a connector WRITE (any method but GET, or a GET that overrides its method) and the `email` capability's `send_email`: never
  tried for real, so "checked, cannot run here" (`changes_data`, `sends_email`) without a try; never a refusal;
* a custom tool (`agentogami_tool_<sha256>`, content-addressed): a `custom_tool` receipt `passed` on `custom_tool_hash(module)`
  (written by the engine when test_scaffold's tests pass, hosts/scaffold_execution), or the engine's own `sandbox_tests_passed`
  event naming that module (the same engine-counted verdict, which never folds: a tool tested before is not stranded, and
  it is never asked again for a verdict the engine already holds). a pure tool's tests run on the workbench with no card
  (hosts/pure_tools.py); the receipt is the same, with the fact `pure`.

A receipt older than the newest `trial_receipts.RECEIPTS_MAX` is folded and can no longer be found: that part needs one new try,
and the refusal says so. A draft made before has no receipts: the check applies to every new build call, so the brain tries
each part once. A committed build, Go live and a card already waiting for the client are not re-checked.

The card (`card_checks`) shows each part as "tried: <fact>" or "checked, cannot run here (<reason>)"; display only, like the
card's `changes`: the approval binds the manifest digest, never this list.

Benchmark: hermes-agent@0a374d16 hermes_cli/goals.py quality gates (a failed gate short-circuits before the judge); pilot_client lesson
02 ("finish refuses until a self-test ran"); Claude Code's Stop hook, which can refuse "done".
"""
from __future__ import annotations

import logging
import re

import httpx

from agentogami.connector_recipes import humanised
from agentogami.hosts import trial_receipts

UNTRIED = 'untried_before_build'          # the refusal's stable reason code
_COUNTS = ('passed', 'cannot_run_here')   # the outcomes that count as checked
CONN_PREFIX, TOOL_PREFIX, KEPT_PREFIX = 'agentogami_conn_', 'agentogami_tool_', 'agentogami_kept_'
EMAIL_CAPABILITY = 'email'                # agentogami/capabilities/email: its send_email is a write, never tried
REFUSAL_LINES = 6                         # NET-NEW: the untried parts one refusal lists; the next names the rest
FREE_SQL_CHECKED = 'checked_against_schema'   # A free-SQL access is checked when staged, never tried
NAME_CHARS = 80                           # NET-NEW: the longest name of a tool on the card, made from its description


def query_args(record: dict) -> dict:
    """The `propose_named_query` arguments a staged kept-query record was made from (what `named_query_hash` hashes)."""
    declaration = record['declaration']
    query = declaration['query']
    optional = set(query.get('optional') or ())   # Proposed as `int?`, stored as `int` plus the optional list
    parameters = {name: kind + ('?' if name in optional else '') for name, kind in query['parameters'].items()}
    return {'credential': declaration['binding']['credential'], 'sql': query['sql'], 'parameters': parameters,
            'tenant_column': query['tenant_column'], 'row_cap': query['row_cap'], 'timeout_ms': query['timeout_ms'],
            'visitor_parameter': query.get('visitor')}


def connector_read_hash(module: str, version: str, operation: str) -> str:
    """= the hash `BrainTrials.connector_read` gives its receipt (the connector's module, recipe version and operation)."""
    return trial_receipts.content_hash({'connector': module, 'version': version, 'operation': operation})


def custom_tool_hash(module: str) -> str:
    """A custom tool's content hash: its module name, which is the sha256 of its whole declaration (code, manifest, tested files)."""
    return trial_receipts.content_hash({'module': module})


def _tested_tools(store, wid) -> frozenset:
    """The custom tool modules this workspace's engine-counted test runs registered (`sandbox_tests_passed`)."""
    from brain.domain_tool_destination import staged_modules
    return frozenset(staged_modules(store, wid))


def _fact(receipt: dict, tries=()) -> dict:
    """What a passing try showed. A query is tried with several values, one of them often with nothing to find: its rows are those of the
    newest try that returned some, with how many of its `tries` (row counts, the newest last) did, so a query that works never reads "0 rows"."""
    facts = receipt.get('facts') or {}
    if receipt['kind'] == 'named_query':
        found = [rows for rows in tries if rows]
        counted = {'tries': len(tries), 'with_rows': len(found)} if len(tries) > 1 else {}
        return {'rows': found[-1] if found else 0, **counted} if tries else {}
    if receipt['kind'] == 'connector_read':
        return {'status': facts['status']} if type(facts.get('status')) is int else {}
    return {'tests': 'passed'}


def _item(kind, name, *, operation=None, title=None, receipt=None, last=None, reason=None, try_with=None, tool=None, tries=()):
    item = {'kind': kind, 'name': name, **({'operation': operation} if operation is not None else {}),
            **({'title': title} if title else {}),
            **({'tool': tool} if tool is not None else {})}
    if receipt is not None:
        state = 'tried' if receipt['outcome'] == 'passed' else 'cannot_run_here'
        return {**item, 'state': state, 'receipt': receipt['id'],
                **({'fact': _fact(receipt, tries)} if state == 'tried' else {'reason': receipt['reason'] or 'not_run_here'})}
    if reason is not None:
        return {**item, 'state': 'cannot_run_here', 'reason': reason}
    return {**item, 'state': 'untried', 'try': try_with,
            **({'last': {'outcome': last['outcome'], 'reason': last['reason']}} if last is not None else {})}


def draft_checks(store, wid, manifest: dict, client_root) -> tuple[list[dict], int]:
    """(one item per named query, connector operation, custom tool and send_email of the draft `manifest` builds; how many
    receipts are folded). Blocking: reads the receipts under the workspace writer, the generated modules from `client_root`."""
    from agentogami.adapters.http import recipe
    from agentogami import custom_tools
    from agentogami.kernel.compose.kept_queries import module_text
    spec = manifest.get('spec') or {}
    modules = [module for module in (spec.get('tools') or {}).get('modules') or ()
               if module.startswith((CONN_PREFIX, TOOL_PREFIX))]
    if not (manifest.get('kept_queries') or modules or EMAIL_CAPABILITY in (spec.get('capabilities') or {})):
        return [], 0   # nothing to check: no receipt is read
    receipts, folded = trial_receipts.read_receipts(store, wid)
    passing, latest, returned = {}, {}, {}   # returned: the row count of each try that read rows, the newest last
    for receipt in receipts:   # oldest first: the newest of each wins
        key = (receipt['kind'], receipt['content_hash'])
        latest[key] = receipt
        if receipt['outcome'] in _COUNTS:
            passing[key] = receipt
        if receipt['outcome'] == 'passed' and type(receipt['facts'].get('row_count')) is int:
            returned.setdefault(key, []).append(receipt['facts']['row_count'])

    def check(kind, subject):
        return passing.get((kind, subject)), latest.get((kind, subject))

    items = []
    for record in manifest.get('kept_queries') or ():
        if 'tables' in record['declaration']['query']:
            # A free-SQL access has no fixed SQL to try; the host checked every table and column against the schema
            # when it staged it, and each statement is checked when the agent sends it
            items.append(_item('free_sql', record['name'], reason=FREE_SQL_CHECKED))
            continue
        subject = trial_receipts.named_query_hash(query_args(record))
        found, last = check('named_query', subject)
        items.append(_item('named_query', record['name'], receipt=found, last=last, tries=returned.get(('named_query', subject), ()),
                           try_with='try_named_query with its proposed arguments unchanged, plus one example per parameter'))
    tested = None
    for module in modules:
        if module.startswith(CONN_PREFIX):
            declared = recipe.decode(recipe.read_declaration(module, module_text(client_root, module)))
            for tool in declared.tools:
                operation = tool['name']
                if not recipe.is_read(tool) or recipe.method_override(tool) is not None:
                    items.append(_item('connector', declared.name, operation=operation, reason='changes_data', title=declared.title))
                    continue
                found, last = check('connector_read', connector_read_hash(module, declared.version, operation))
                items.append(_item('connector', declared.name, operation=operation, receipt=found, last=last, title=declared.title,
                                   try_with=f'try_connector_read with connector {module} and operation {operation}'))
        elif module.startswith(TOOL_PREFIX):
            declared = custom_tools.read_declaration(module, module_text(client_root, module))
            found, last = check('custom_tool', custom_tool_hash(module))
            if found is None:
                tested = _tested_tools(store, wid) if tested is None else tested
                if module in tested:   # the engine's own verdict (module docstring): checked, its tests passed
                    found = {'id': None, 'kind': 'custom_tool', 'outcome': 'passed', 'reason': None, 'facts': {}}
            # The card shows what the client approves of the tool: purpose, inputs, output and its code's hash; `pure`
            # only when the engine's own receipt says its tests ran on the workbench as a pure tool (hosts/pure_tools.py)
            from agentogami.hosts.pure_tools import card_tool
            shown = {**card_tool(declared), 'pure': (found or {}).get('facts', {}).get('pure') is True}
            items.append(_item('custom_tool', declared['name'], receipt=found, last=last, tool=shown,
                               try_with=f"test_scaffold on {declared['name']} version {declared.get('version')}"))
    if EMAIL_CAPABILITY in (spec.get('capabilities') or {}):
        items.append(_item('email', 'send_email', reason='sends_email'))
    return items, folded


_KIND_WORDS = {'named_query': 'named query', 'connector': 'connector', 'custom_tool': 'custom tool', 'free_sql': 'free SQL'}


def untried_refusal(items: list[dict], folded: int) -> str:
    """The refusal `brain.build_agent` shows while `items` hold an untried part: the stable code, each part and the exact try."""
    untried = [item for item in items if item['state'] == 'untried']
    lines = []
    for item in untried[:REFUSAL_LINES]:
        what = f"{_KIND_WORDS[item['kind']]} {item['name']}" + (f", read {item['operation']}" if 'operation' in item else '')
        last = item.get('last')
        if last is not None:
            what += f" (its last try {last['outcome']}" + (f": {last['reason']}" if last['reason'] else '') + '; fix it first)'
        lines.append(f"{what}: {item['try']}")
    more = len(untried) - len(lines)
    text = (f'brain.build_agent was refused ({UNTRIED}): a build adds only what was tried, and {len(untried)} part'
            f"{'' if len(untried) == 1 else 's'} of this draft {'has' if len(untried) == 1 else 'have'} no passing try of "
            'its current version (an edit after a try needs a new try). Nothing was built and no approval was asked. Try '
            'each once, then call brain.build_agent again with the same spec_hash: ' + ' | '.join(lines))
    if more > 0:
        text += f' | and {more} more, named when you build again'
    if folded:
        text += (f' Only the newest {trial_receipts.RECEIPTS_MAX} tries are kept ({folded} older ones are folded), so a part '
                 'tried long ago needs one new try.')
    return text


def connection_names(client_root, *manifests) -> dict[str, str]:
    """{module id: what the person called it} for every connection module of `manifests` (None: no such build): a connected
    API by its title, a connected MCP server by its name, a kept query or a tool the Brain wrote by its name in words. Display only, so
    the card and its history never show a module id; a module that cannot be read is left out. Blocking."""
    from agentogami import custom_tools
    from agentogami.adapters.http import recipe
    from agentogami.client_mcp import PREFIX as MCP_PREFIX
    from agentogami.kernel.compose.kept_queries import client_mcp_servers, module_text
    names, servers = {}, []
    for manifest in filter(None, manifests):
        spec = manifest.get('spec') or {}
        kept = {record.get('module'): record.get('name') for record in manifest.get('kept_queries') or ()}
        for module in (spec.get('tools') or {}).get('modules') or ():
            if module.startswith(KEPT_PREFIX) and kept.get(module):
                names[module] = humanised(kept[module])
            elif module.startswith(MCP_PREFIX):
                servers.append(module)
            elif module.startswith((CONN_PREFIX, TOOL_PREFIX)):
                try:
                    text = module_text(client_root, module)
                    if module.startswith(TOOL_PREFIX):
                        names[module] = humanised(custom_tools.read_declaration(module, text)['name'])
                        continue
                    declared = recipe.decode(recipe.read_declaration(module, text))
                    names[module] = declared.title or humanised(declared.name)
                except Exception as error:   # noqa: BLE001 - display only: the build's own check refuses by itself
                    logging.getLogger(__name__).warning("a connection's name could not be read (%s)", type(error).__name__)
    for module in servers:   # one at a time: two builds may name their own module for one server
        for name in client_mcp_servers(client_root, [module]):
            names[module] = name
    return names


def _short_name(description: str) -> str:
    """A tool's description as its name on the card: whole when it fits `NAME_CHARS`, else what stands before its first full stop or
    semicolon, else its start, ended after a whole word (a text with no space, such as Chinese, at the limit) with "…"."""
    said = ' '.join(description.split())
    for name in (said, re.split(r'(?<=[.!?])\s+(?=[^\W_a-z])|(?<=[。！？])|;\s', said)[0]):
        name = name.rstrip('.。')
        if len(name) <= NAME_CHARS:
            return name
    head, space, _ = name[:NAME_CHARS].rpartition(' ')
    return (head.rstrip(',:') if space else name[:NAME_CHARS - 1]) + '…'


def tool_names(manifest: dict, client_root) -> dict[str, str]:
    """{tool: what the Brain or the client's own document calls it} for the operations of the connected APIs of `manifest`: the
    description (`_short_name`), when no other tool has the same one. Every other tool is said by its `humanised` id,
    in every place of the card. Display only: a module that cannot be read names nothing. Blocking."""
    from agentogami.adapters.http import recipe
    from agentogami.kernel.compose.kept_queries import module_text
    found = {}
    for module in ((manifest.get('spec') or {}).get('tools') or {}).get('modules') or ():
        if module.startswith(CONN_PREFIX):
            try:
                tools = recipe.decode(recipe.read_declaration(module, module_text(client_root, module))).tools
            except Exception as error:   # noqa: BLE001 - display only: the build's own check refuses by itself
                logging.getLogger(__name__).warning("a connection's tools could not be named (%s)", type(error).__name__)
                continue
            for tool in tools:
                if said := _short_name(tool.get('description') or ''):
                    found[tool['name']] = said
    said = [name.casefold() for name in found.values()]
    return {tool: name for tool, name in found.items() if said.count(name.casefold()) == 1}


def reached(manifest: dict, client_root) -> list[dict]:
    """[{name, host, keys}] per connection the build of `manifest` can reach, for Settings: a connected API by its title, an MCP server by
    its name, each database its saved queries read (name None: its key card says it) and a tool the Brain wrote that names a host.
    `keys`: the credential refs it uses, none for a service without a key. A module that cannot be read is left out. Blocking."""
    from agentogami import custom_tools
    from agentogami.adapters.http import recipe
    from agentogami.client_mcp import host_of, ref_of
    from agentogami.kernel.compose.kept_queries import client_mcp_servers, module_text
    found, modules = [], ((manifest.get('spec') or {}).get('tools') or {}).get('modules') or ()
    for module in modules:
        try:
            if module.startswith(CONN_PREFIX):
                declared = recipe.read_declaration(module, module_text(client_root, module))
                found.append({'name': declared['title'] or humanised(declared['name']), 'host': httpx.URL(declared['base_url']).host,
                              'keys': sorted(recipe.hosts_of(declared))})
            elif module.startswith(TOOL_PREFIX):
                declared = custom_tools.read_declaration(module, module_text(client_root, module))
                if declared['egress']:
                    found.append({'name': humanised(declared['name']), 'host': ', '.join(declared['egress']),
                                  'keys': sorted(custom_tools.refs_of(declared))})
        except Exception as error:   # noqa: BLE001 - a list to read: one part that cannot be read never hides the rest
            logging.getLogger(__name__).warning('what a connection reaches could not be read (%s)', type(error).__name__)
    found += [{'name': name, 'host': host_of(declared), 'keys': [ref] if (ref := ref_of(declared)) else []}
              for name, declared in client_mcp_servers(client_root, modules).items()]
    databases = {}
    for record in manifest.get('kept_queries') or ():
        binding = record['declaration']['binding']
        databases[binding['credential']] = {'name': None, 'host': binding['destination']['host'], 'keys': [binding['credential']]}
    return [*found, *databases.values()]


def _held(manifest: dict, client_root) -> dict[str, tuple[set, set]]:
    """{connection's name: (its modules, the tools this build has of it)}. Blocking."""
    from agentogami.adapters.http import recipe
    from agentogami.kernel.compose.kept_queries import module_text
    spec, held = manifest.get('spec') or {}, {}
    for module, name in connection_names(client_root, manifest).items():
        if module.startswith(CONN_PREFIX):
            tools = {tool['name'] for tool in recipe.decode(recipe.read_declaration(module, module_text(client_root, module))).tools}
        else:
            tools = set(((spec.get('mcp') or {}).get(name) or {}).get('allow') or ())
        modules, had = held.setdefault(name, (set(), set()))
        modules.add(module)
        had.update(tools)
    return held


def connection_changes(before: dict | None, after: dict, client_root) -> list[dict]:
    """[{name, added, removed, at_once, asks}] per connection both builds have in another version, for the card's changes: the names of
    its tools that are new, that are gone, that now go through at once and that he now confirms each time. None of the four: something
    else in it changed, such as the fields a read gives. Blocking."""
    if not before:
        return []
    try:
        old, new = _held(before, client_root), _held(after, client_root)
        was, now = ({tool for tool, _, answer, _ in actions_of(manifest, client_root) if answer and answer['at_once']}
                    for manifest in (before, after))
        names = {**tool_names(before, client_root), **tool_names(after, client_root)}
    except Exception as error:   # noqa: BLE001 - display only: the card then says that it changed, not what
        logging.getLogger(__name__).warning("what changed in a connection could not be read (%s)", type(error).__name__)
        return []
    found = []
    for name in sorted(old.keys() & new.keys()):
        (modules, had), (new_modules, has) = old[name], new[name]
        if modules != new_modules:
            parts = {'added': has - had, 'removed': had - has, 'at_once': (has & now) - was, 'asks': (had & has & was) - now}
            found.append({'name': name, **{key: sorted(names.get(tool) or humanised(tool) for tool in tools)
                                           for key, tools in parts.items() if tools}})
    return found


def connection_tools(manifest: dict, client_root, audience: str | None) -> list[dict]:
    """[{connection, host, runs, asks, visitors}] per MCP server the client connected: the host its address names, and, of the tools
    this build lets the agent use, those that run without asking (its reads), those that ask on every call (an action the client lets
    through is in neither list: `card_actions` says it), and, on an agent for
    customers, the reads a website visitor can ask for. Read from the build's own module and allowlist, which the approval binds;
    display only. Blocking."""
    from agentogami.client_mcp import VISITOR_READ_SCOPE, host_of
    from agentogami.kernel.compose.kept_queries import client_mcp_servers
    spec = manifest.get('spec') or {}
    found = []
    for name, declaration in sorted(client_mcp_servers(client_root, (spec.get('tools') or {}).get('modules') or ()).items()):
        allow = ((spec.get('mcp') or {}).get(name) or {}).get('allow') or {}
        runs = sorted(tool for tool, entry in allow.items() if entry.get('effect') == 'read')
        through = {tool for tool, entry in (declaration.get('tools') or {}).items() if (entry.get('runs') or {}).get('at_once') is True
                   and entry.get('schema') == (allow.get(tool) or {}).get('schema')}
        if allow:
            found.append({'connection': name, 'host': host_of(declaration), 'runs': runs, 'asks': sorted(set(allow) - set(runs) - through),
                          **({'visitors': [tool for tool in runs if VISITOR_READ_SCOPE in (allow[tool].get('scopes') or ())]}
                             if audience == 'customer' else {})})
    return found


def actions_of(manifest: dict, client_root) -> list[tuple[str, str, dict | None, bool]]:
    """(tool, the connection it is of, the client's answer or None, whether its server itself calls it a change or destructive) per
    action of a connected API or MCP server this build lets the agent take. Read from the build's own modules, which the approval
    binds. Blocking."""
    from agentogami.adapters.http import recipe
    from agentogami.kernel.compose.kept_queries import client_mcp_servers, module_text
    spec = manifest.get('spec') or {}
    modules = (spec.get('tools') or {}).get('modules') or ()
    connectors = [recipe.decode(recipe.read_declaration(module, module_text(client_root, module)))
                  for module in modules if module.startswith(CONN_PREFIX)]
    found = [(tool['name'], declared.title or declared.name, tool.get('runs'), False)
             for declared in connectors for tool in declared.tools if not recipe.is_read(tool)]
    for server, declaration in sorted(client_mcp_servers(client_root, modules).items()):
        listed = declaration.get('tools') or {}
        for tool, entry in sorted((((spec.get('mcp') or {}).get(server) or {}).get('allow') or {}).items()):
            if entry.get('effect') != 'read':
                same = (listed.get(tool) or {}).get('schema') == entry.get('schema')
                found.append((tool, server, listed[tool].get('runs') if same else None,
                              (listed.get(tool) or {}).get('changes_by_its_server') is True))
    return found


def _action_name(name: str, of: str, names: dict[str, str], found: list[tuple]) -> str:
    """The action `name` as the card says it, with its connection `of` when the build's actions (`found`) are of more than one."""
    return (names.get(name) or humanised(name)) + (f' ({of})' if len({where for _, where, *_ in found}) > 1 else '')


def card_actions(manifest: dict, client_root, audience: str | None) -> list[dict]:
    """[{name, runs, said, asked, changes_by_its_server, limit, limit_each}] per action (`actions_of`) by its plain name: `runs` is the client's
    answer, `at_once` (it goes through), `asks` (he confirms each call) or `unanswered` (it asks as well), with his exact words and, for a
    short reply, the Brain's question it answered, and how many go through in an hour for all website visitors together (`limit`) and
    for one of them (`limit_each`), absent for an agent only his team uses. An action is `at_once` here exactly when compose lets it
    through (kernel/compose/words.py). Blocking."""
    from agentogami.kernel.policy.by_word import CALLS_PER_AGENT, CALLS_PER_VISITOR
    found, shown = actions_of(manifest, client_root), []
    names = tool_names(manifest, client_root)
    for name, of, answer, by_server in found:
        runs = 'unanswered' if not answer else 'at_once' if answer['at_once'] else 'asks'
        shown.append({'name': _action_name(name, of, names, found), 'runs': runs,
                      **({key: answer[key] for key in ('said', 'asked') if key in answer} if answer else {}),
                      **({'changes_by_its_server': True} if by_server else {}),
                      **({'limit': CALLS_PER_AGENT, 'limit_each': CALLS_PER_VISITOR} if runs == 'at_once' and audience == 'customer' else {})})
    return shown


def at_once_before(manifest: dict | None, client_root, names: dict[str, str]) -> list[str]:
    """The actions that go through at once in the build the client approved before, for the card's changes; none when it cannot be read,
    so each one of the new build is then said to be new. `names`: the new build's (`tool_names`), so an action only
    described in other words is no change."""
    try:
        found = actions_of(manifest or {}, client_root)
        return [_action_name(name, of, names, found) for name, of, answer, _ in found if answer and answer['at_once']]
    except Exception as error:   # noqa: BLE001 - display only
        logging.getLogger(__name__).warning("the actions of the last build could not be read (%s)", type(error).__name__)
        return []


def card_view(store, wid, manifest: dict, client_root) -> dict:
    """{'checks': card_checks(...)} for a draft with a query, a connector, a custom tool or send_email, and {'visitors':
    visitor_lines(...)} for a customer agent with reads; {} for one with none (its card reads as before) or when they cannot be
    read (the card then claims nothing). Blocking."""
    try:
        lines = visitor_lines(manifest, client_root)
    except Exception as error:   # noqa: BLE001 - display only: the build's own check refuses by itself
        logging.getLogger(__name__).warning("the build card's visitor lines could not be read (%s)", type(error).__name__)
        lines = {}
    visitors = {'visitors': lines} if lines else {}
    try:
        items, _ = draft_checks(store, wid, manifest, client_root)
    except Exception as error:   # noqa: BLE001 - display only: the build's own check refuses by itself
        logging.getLogger(__name__).warning("the build card's checks could not be read (%s)", type(error).__name__)
        return visitors
    if not items:
        return visitors
    return {'checks': card_checks(items), **visitors}


_READ_VERBS = frozenset({'get', 'find', 'list', 'read', 'fetch', 'show', 'search', 'check', 'lookup'})


def _plain_name(name: str) -> str:
    """A read's name as a person says it: `get_stock` is "stock", `free_tables` "free tables"."""
    words = [word for word in name.split('_') if word]
    return humanised(' '.join(words[1:] if len(words) > 1 and words[0].lower() in _READ_VERBS else words))


_IDENTIFIER_WORDS = frozenset({'number', 'no', 'nr', 'num', 'id', 'uuid', 'ref', 'reference', 'code'})


def _record(name: str, by: str) -> str:
    """What one record of the lookup `name` is called, for "the {by} of one {record}": the thing the visitor's detail identifies when the
    lookup's own name has it too (`task_number` of `get_task_project` is of a task), else the name itself (`find_order` by `number`)."""
    of = humanised(by).split()
    thing = of[:-1] if of and of[-1] in _IDENTIFIER_WORDS else []
    return ' '.join(thing) if thing and set(thing) <= set(humanised(name).split()) else _plain_name(name)


def _plain_fields(paths) -> list[str]:
    """Fields as a person says them: `order.delivery_date` is "delivery date", `userId` "user id", and with its way in front when two end alike."""
    last = [path.rsplit('.', 1)[-1] for path in paths]
    return list(dict.fromkeys(humanised(end if last.count(end) == 1 else path) for path, end in zip(paths, last)))


def _query_fields(query: dict) -> list[str]:
    """The columns a saved query returns, without the one the platform filters the account by; [] when it returns *."""
    from agentogami.adapters.sql import result_columns
    return [name for name in result_columns(query['sql']) if name.casefold() != (query.get('tenant_column') or '').casefold()]


def team_reads(manifest: dict, client_root) -> frozenset:
    """The tool names of the reads of the client's API or database that only the client's team can use (`visitor_lines`' `team`).
    Blocking; raises ValueError or OSError when a connector's module cannot be read."""
    from agentogami import connector_recipes
    from agentogami.adapters.http import recipe
    from agentogami.kernel.compose.kept_queries import module_text
    found = {record['name'] for record in manifest.get('kept_queries') or ()
             if not any(record['declaration']['query'].get(mark) for mark in ('lookup', 'visitor', 'public'))}
    for module in ((manifest.get('spec') or {}).get('tools') or {}).get('modules') or ():
        if module.startswith(CONN_PREFIX):
            tools = recipe.decode(recipe.read_declaration(module, module_text(client_root, module))).tools
            found.update(connector_recipes.visitor_reads({'tools': tools})['staff_only'])
    return frozenset(found)


def visitor_lines(manifest: dict, client_root) -> dict:
    """Who can ask for each read of a customer agent, for the card's plain lines: `public` (any website visitor), `lookups` (one
    record, by the details the visitor gives; `single` when that is one identifier, so the client may ask for a second check),
    `signed` (a signed-in visitor's own records) and `team` (staff only). `fields` of a lookup, and `shows` of any other read, are what
    the read gives when it gives chosen fields only. Every read a visitor can call is in one of them. Names only, never a module id.
    Display only: the approval binds the manifest's digest, which this only reads. {} for any other audience and for an agent with no
    such read. Blocking."""
    from agentogami import connector_recipes
    from agentogami.adapters.http import recipe
    from agentogami.kernel.compose.kept_queries import module_text
    spec = manifest.get('spec') or {}
    from agentogami.hosts.buildspec_destination import _built_choices   # the audience the card itself shows
    if _built_choices(manifest)['audience'] != 'customer':
        return {}
    connectors = [recipe.decode(recipe.read_declaration(module, module_text(client_root, module)))
                  for module in (spec.get('tools') or {}).get('modules') or () if module.startswith(CONN_PREFIX)]
    found = []   # (who, the read's name, the connection it is of, what a visitor gives for a lookup, whether by one value, its fields)
    for declared in connectors:
        reads = connector_recipes.visitor_reads({'tools': declared.tools})
        of = f' ({declared.title or declared.name})' if len(connectors) > 1 else ''
        for who, kind in (('public', 'public'), ('lookups', 'lookup'), ('signed', 'bound'), ('team', 'staff_only')):
            for name in reads[kind]:
                tool = declared.tool(name)
                asked = tool.get('lookup') or {}
                by = [param['name'] for param in tool['params'] if param['required'] or param['name'] == asked.get('param')]
                found.append((who, name, of, by, asked.get('single') is True, tool.get('keep') or []))
    for record in manifest.get('kept_queries') or ():
        query = record['declaration']['query']
        who = ('lookups' if query.get('lookup') else 'signed' if query.get('visitor') else 'public' if query.get('public') is True
               else 'team')
        first = (query.get('lookup') or {}).get('param')
        others = sorted(set(query.get('parameters') or ()) - set(query.get('optional') or ()) - {first})
        found.append((who, record['name'], '', [first, *others], not others, [] if who == 'team' else _query_fields(query)))
    names, short = tool_names(manifest, client_root), [_plain_name(name) for _, name, *_ in found]
    lines = {'public': [], 'lookups': [], 'signed': [], 'team': [], 'shows': []}
    for (who, name, of, by, single, fields), plain in zip(found, short):
        shown, fields = (names.get(name) or (plain if short.count(plain) == 1 else humanised(name))) + of, _plain_fields(fields)
        if who == 'lookups':   # said as a record he can see one of, never as the action that reads it
            lines[who].append({'name': _record(name, by[0] if by else '') + of, 'by': [humanised(part) for part in by], 'single': single,
                               'fields': fields})
            continue
        lines[who].append(shown)
        if fields:
            lines['shows'].append({'name': shown, 'fields': fields})
    return lines if found else {}


def card_checks(items: list[dict]) -> dict:
    """The build card's `checks`: per part its kind, name (and operation, and the connection's own title), state, and the fact (tried) or
    reason (cannot run)."""
    keep = ('kind', 'name', 'operation', 'title', 'state', 'fact', 'reason', 'tool')
    return {'items': [{key: item[key] for key in keep if key in item} for item in items]}
