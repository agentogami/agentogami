"""(lean brain trial, LEAN.md item 2): `load_agent`, the agent folder made the typed draft.

The brain writes `work/agent/` on its workbench with the ws_ file tools (`brain.agent_folder` is the format) and calls this tool.
The host reads the folder (`_BoundDesigner.work_folder`), stages its database reads through the same host stager
`propose_named_query` uses, reads the workspace's knowledge sources and the client's own words as `propose_agent_ops` does, and hands
the rest to the designer's destination (`BrainDesignerDestination.load_folder`), which scaffolds the folder's tools as
`propose_domain_tool` does and lands the batch the folder translates to through the one batch path. Same declaration shape as
`propose_agent_ops` (a WRITE_IDEMPOTENT write of the DRAFT only, no card, no build): building is `brain.build_agent` on the
`spec_hash` this returns, and needs the client. Offered only in prompt pack p14 (brain/kernel.py).

When the folder does not exist yet and a typed draft does (a design continued from the p13 tools), the reply carries the folder
that loads into that draft (`agent_folder.folder_files`), for the brain to write with ws_write once: the host does not write the
workbench itself, whose files have one writer (the tasks capability's file tools).
"""
from __future__ import annotations

import asyncio
import json
from functools import partial
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from agentogami.api import NEVER, EffectClass, NativeToolLostResponseFixture, ToolOutcome, ToolSpec, tool
from brain import agent_folder
from brain.connector_drafts import writes_note
from brain.designer_tools import _bound, user_texts
from brain.proposal import PROPOSAL_REPLAY_WINDOW_S
from brain.ext.workspace import WorkspaceError

# under work/, each part a plain name (no `..`, no empty part)
_PATH = r'^work(/[A-Za-z0-9_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*){1,8}$'


class LoadAgentArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    path: Annotated[str, StringConstraints(pattern=_PATH)] = Field(default=agent_folder.FOLDER, description=(
        'The agent folder on your workbench; work/agent unless you keep it elsewhere under work/.'))


def _resource(args, ctx):
    bound = _bound(ctx)
    if bound.check is not None:
        bound.check()
    return bound.destination.resource()


# The tests of a folder tool run inside this call (hosts/folder_tests.py: test_scaffold as a dispatched child, bounded by its
# own sandbox timeout), so the call's bound covers one such run and the load around it; a failed run's output is the designed code's
# and the data its tests read, so the reply is labelled untrusted data as test_scaffold's is
LOAD_AGENT_TIMEOUT_S = 900.0


@tool(ToolSpec(name='load_agent', version='1', input_model=LoadAgentArgs, scopes=('workspace.propose',),
    effect=EffectClass.WRITE_IDEMPOTENT, approval=NEVER, resolve_resource=_resource,
    resolve_preconditions=lambda args, ctx: _bound(ctx).destination.preconditions(),
    idempotency_window_s=PROPOSAL_REPLAY_WINDOW_S, timeout_s=LOAD_AGENT_TIMEOUT_S, untrusted=True,
    # the reverse step hands back a whole folder (instructions up to 16,000 characters, tools up to 64 KiB each)
    max_result_tokens=40_000))
async def load_agent(action, ctx):
    """Load the agent folder (work/agent: agent.yaml, instructions.md, tools/<name>.py with tools/<name>_test.py, access.yaml) into
    the agent's draft. Every problem of the folder comes back at once, each with its file, the problem and the fix; nothing is
    changed until the folder loads whole. A tool's tests run in this call when its current code has no passing run: it loads when
    they pass, and when they fail it waits, with the end of the test output, while the rest loads. Loading the same folder again
    changes nothing. The reply's spec_hash is what brain.build_agent takes. This never builds or deploys. With no folder yet, it
    returns the folder of the current draft to write."""
    bound = _bound(ctx)
    if (action.prepared.call_key[0], action.generation) != (bound.run_id, bound.generation):
        raise WorkspaceError('designer run binding changed')
    if bound.work_folder is None:
        return ToolOutcome.no_effect_failure(model_result=json.dumps({'ok': False, 'findings': [agent_folder.finding(
            '', 'this host cannot read the agent folder', 'Tell the client.')]}))
    path = action.prepared.model_dump(mode='json')['args'].get('path') or agent_folder.FOLDER
    read = await bound.work_folder(path)
    files = read.get('files') or {}
    skipped = [agent_folder.finding(name, f'not read: {why}', 'Keep the folder to the files the format names, as UTF-8 text.')
               for name, why in read.get('skipped') or ()]
    if agent_folder.AGENT_FILE not in files:
        return await asyncio.to_thread(_no_folder, bound, path, files, skipped)
    check = None if bound.check is None else partial(bound.check, action)
    folder, _ = agent_folder.parse(files)
    queries, query_findings, notes, profiles = await _stage_queries(bound, folder, check)
    texts = user_texts(getattr(ctx, '_messages', ()) or (), None if bound.client_texts is None else await bound.client_texts())
    said = (await bound.client_said() if getattr(bound, 'client_said', None) is not None
            and any(raw.get('runs') for raw in folder.plugin_files.values()) else ())
    connectors, plugin_findings, plugin_notes, waiting_plugins = await _stage_plugins(bound, folder, check, said)
    pins = tuple(dict.fromkeys((folder.knowledge or {}).get('pinned') or ()))
    measured = tuple(dict.fromkeys([*pins, *((folder.knowledge or {}).get('searched') or ())]))
    # The sources the folder names are measured (content hash, pinned size), as propose_agent_ops' are
    knowledge = None if bound.knowledge is None else await (bound.knowledge(measured) if measured else bound.knowledge())
    tested = await _run_tool_tests(bound, files, read.get('task'), folder)
    return await asyncio.to_thread(partial(bound.destination.execute, action, files=files, task=read.get('task'), check=check,
        user_texts=texts, knowledge=knowledge, queries=queries, query_findings=[*query_findings, *plugin_findings, *skipped],
        notes=[*notes, *plugin_notes], profiles=profiles, connectors=connectors, waiting_plugins=waiting_plugins, tested=tested))


async def _run_tool_tests(bound, files, task, folder):
    """{tool name: result} of the tests this call ran: each folder tool whose staged version has no passing run is staged
    (as the load stages it) and its tests run as test_scaffold runs them, a dispatched child of this operation (hosts/folder_tests.py);
    the engine records the result. None when nothing ran (no tool waits, or this host cannot run them: the reply then names the
    test_scaffold call, as before)."""
    if getattr(bound, 'tool_tests', None) is None or not task or not folder.tools:
        return None
    waiting = await asyncio.to_thread(bound.destination.stage_folder_tools, files)
    if not waiting:
        return None
    return await bound.tool_tests(task, waiting)


async def _stage_queries(bound, folder, check):
    """({query name: staged module}, [finding], [note], {query name: profile}): each access.yaml query through the host's
    named-query stager, the same call `propose_named_query` makes (its arguments checked by that tool's own model first). The
    staged records are inert until the batch switches their modules on, and the client approves each exact query on the build
    card. A note is what the stager says beside a staged query (the columns a free-SQL list leaves out), never a refusal.
    A profile is the stager's own column profile of a free-SQL list, returned as propose_named_query
    returns it: the host computed it under its rules (real values only on a login the client marked as theirs, which also marks
    the run so nothing goes out); nothing is computed here."""
    from pydantic import ValidationError
    from brain.designer_destination import left_out_note
    from brain.named_query_tools import NamedQueryArgs
    staged, found, notes, profiles = {}, [], [], {}
    queries = (folder.access or {}).get('queries') or {}
    if queries and bound.named_queries is None:
        return {}, [agent_folder.finding(agent_folder.ACCESS_FILE, 'this host cannot read a database for the agent',
                                         'Tell the client.')], [], {}
    for name, args in queries.items():
        try:
            args = NamedQueryArgs.model_validate(args).model_dump(mode='json', exclude_none=True)
        except ValidationError as error:
            for item in error.errors(include_url=False, include_input=False)[:3]:
                where = '.'.join(str(part) for part in item['loc'])
                found.append(agent_folder.finding(agent_folder.ACCESS_FILE, f'queries.{name}.{where}: {item["msg"]}',
                                                  f'Fix queries.{name} in access.yaml.'))
            continue
        if check is not None:
            await asyncio.to_thread(check)
        try:
            result = await bound.named_queries.stage(args)
        except Exception as error:   # the host's own refusal is words for the designer; anything else is a real error
            if type(error).__name__ != 'QueryRefused':
                raise
            found.append(agent_folder.finding(agent_folder.ACCESS_FILE, f'queries.{name}: {str(error)[:800]}',
                                              f'Change queries.{name} as it says.'))
            continue
        staged[name] = result['module']
        note = left_out_note(result.get('left_out'))
        if note:
            notes.append(f'queries.{name}: {note}')
        if isinstance(result.get('profile'), dict):
            profiles[f'queries.{name}'] = result['profile']
    return staged, found, notes, profiles


async def _stage_plugins(bound, folder, check, said=()):
    """({name: connector module}, [finding], [note], [waiting]): each plugins/<name>.yaml through propose_connector's own
    destination
    (`BrainConnectorDestination.from_folder`: its argument model, importer, stager, limits and ledger), so every refusal of
    propose_connector is the folder's finding by its file. A staged connector is inert until the batch switches its module on;
    its key is entered by the client on its card, never in the folder, and each write it makes waits for approval when the agent
    runs (compose gives a connector write the deployment's reviewer) unless `runs` holds the client's answer that it goes through, in
    words of `said` (what they typed, client_words.Said). An MCP server takes propose_connector's two steps: its
    address is recorded (source mcp), then, once the client's key is on its card, its tools are listed with that key and
    classified by the host (`bound.mcp`, source mcp_discover); until then it waits, and the rest of the folder loads."""
    from pydantic import ValidationError
    from brain.facts import CONNECTIONS_CLOSED, connections_closed
    staged, found, notes, waiting = {}, [], [], []
    if not folder.plugin_files:
        return staged, found, notes, waiting
    if getattr(bound, 'principal', None) is not None and connections_closed(bound.principal):
        # Issue #112, as propose_connector: the key goes on a card this person cannot save, so nothing is staged
        return staged, [agent_folder.finding(f'plugins/{name}.yaml', CONNECTIONS_CLOSED, 'Tell the client.')
                        for name in sorted(folder.plugin_files)], notes, waiting
    destination = bound.destination.connectors
    for name, raw in sorted(folder.plugin_files.items()):
        file = f'plugins/{name}.yaml'
        if raw['source'] == 'mcp':
            waited = await _stage_mcp(bound, destination, name, raw, check, found, said, notes)
            if waited is not None:
                waiting.append(waited)
            continue
        try:
            outcome = await asyncio.to_thread(partial(destination.from_folder, raw, check=check, said=said))
        except ValidationError as error:
            for item in error.errors(include_url=False, include_input=False)[:3]:
                where = '.'.join(str(part) for part in item['loc'] if part not in ('name', 'source', 'text')) or raw['source']
                found.append(agent_folder.finding(file, f'{where}: {item["msg"]}', f'Fix {where} in {file}.'))
            continue
        result = json.loads(outcome.model_result)
        if not result.get('ok'):
            found.append(agent_folder.finding(file, str(result.get('error'))[:800], f'Change {file} as it says.'))
        elif not isinstance(result.get('module'), str):
            found.append(agent_folder.finding(file, 'this host cannot make a connector of it (no tool of an agent could call the '
                                              'API)', 'Tell the client.'))
        else:
            staged[name] = result['module']
            notes.append(_connector_note(file, result, result.get('writes') or (), result.get('runs') or {}))
    return staged, found, notes, waiting


async def _stage_mcp(bound, destination, name, raw, check, found, said, notes):
    """One MCP server of the folder through propose_connector's two steps; a finding on refusal, the waiting finding (returned)
    while its tools cannot be listed yet, None once it is listed (the batch then switches it on with add_mcp_server)."""
    from pydantic import ValidationError
    from brain.client_words import answered
    from brain.connector_drafts import ConnectorArgs
    file = f'plugins/{name}.yaml'
    try:
        outcome = await asyncio.to_thread(partial(destination.from_folder, {key: raw[key] for key in (
            'name', 'source', 'text', 'auth') if key in raw}, check=check))
    except ValidationError as error:
        for item in error.errors(include_url=False, include_input=False)[:3]:
            where = '.'.join(str(part) for part in item['loc'] if part not in ('name', 'source', 'text')) or 'mcp'
            found.append(agent_folder.finding(file, f'{where}: {item["msg"]}', f'Fix {where} in {file}.'))
        return None
    result = json.loads(outcome.model_result)
    if not result.get('ok'):
        found.append(agent_folder.finding(file, str(result.get('error'))[:800], f'Change {file} as it says.'))
        return None
    engine = getattr(bound.destination, 'engine', None)
    listed = getattr(engine, 'staged_mcp_servers', None)
    held = (listed(destination.store, destination.workspace_id) if listed is not None else {}).get(name)
    # the file says how its actions run: an answer taken out of it makes the tool ask again
    given = raw.get('runs') or {}
    now = {} if held is None else {tool: entry['runs'] for tool, entry in held['entries'].items() if entry.get('runs')}
    if given:
        try:
            runs = ConnectorArgs.model_validate({'name': name, 'source': 'mcp_discover', 'text': 'runs', 'runs': given}).runs
        except ValidationError as error:
            found.extend(agent_folder.finding(file, f"{'.'.join(map(str, item['loc']))}: {item['msg']}", f'Fix runs in {file}.')
                         for item in error.errors(include_url=False, include_input=False)[:3])
            return None
        given, refused = answered(runs, said, now)
        if refused is not None:
            found.append(agent_folder.finding(file, refused, f'Fix runs in {file}.'))
            return None
    if held is not None and given == now:
        return None
    open_server = result.get('ref') is None   # A server without a login: no key, so no card
    card = ('Check the address in the file, then call load_agent again. If the server does want a login, write how in the file (auth: '
            '{kind: bearer}, header or oauth_sign_in).' if open_server else
            f'Open one http card with exactly the ref {result.get("ref")} (record_connection_need kind http): the client enters '
            "the server's key there, or signs in, never in the chat. When they have, call load_agent again: it lists the "
            "server's tools with that key and switches it on. If the server asks for no login, write auth: {kind: none} in the file "
            'instead, and open no card.')
    if getattr(bound, 'mcp', None) is None:
        return agent_folder.finding(file, "this host cannot list an MCP server's tools", 'Tell the client.')
    if check is not None:
        await asyncio.to_thread(check)
    if held is None:
        discovered = await bound.mcp(name, module=result.get('module'))
        if not isinstance(discovered, dict) or discovered.get('ok') is not True:
            why = str((discovered or {}).get('error') or 'its tools could not be listed')[:400]
            waits = 'its tools could not be listed' if open_server else 'waits for its key'
            return agent_folder.finding(file, f'the MCP server {name} is connected as a draft and {waits}: {why}', card)
        await _list_mcp(destination, name, file, check, found, said, discovered)
    if given != now and not found:
        await _answer_mcp(bound, destination, name, file, check, found, said, given)
    if not found:
        entries = (await asyncio.to_thread(destination.connected_mcp, name)).get('entries') or {}
        writes = [tool for tool in raw.get('tools') or entries if (entries.get(tool) or {}).get('effect') not in (None, 'read')]
        if writes:
            notes.append(f'{file}: ' + writes_note(writes[:20], {tool: entries[tool]['runs'] for tool in writes if entries[tool].get('runs')},
                                                   'tool', [tool for tool in writes if entries[tool].get('changes_by_its_server')]).rstrip())
    return None


async def _list_mcp(destination, name, file, check, found, said, discovered, runs=None, again=False):
    # the listing's module names this server's address and key, so a new address is listed again, never answered from before
    request = {'name': name, 'source': 'mcp_discover', 'text': str(discovered.get('module')), 
               **({'runs': {tool: {key: answer[key] for key in ('at_once', 'said')} for tool, answer in runs.items()}} if runs else {})}
    outcome = await asyncio.to_thread(partial(destination.from_folder, request, check=check, discovered=discovered, said=said, again=again))
    answer = json.loads(outcome.model_result)
    if not answer.get('ok'):
        found.append(agent_folder.finding(file, str(answer.get('error'))[:800], f'Change {file} as it says.'))


async def _answer_mcp(bound, destination, name, file, check, found, said, given):
    """The client's answers (`given`: as `client_words.answered` keeps them) on a listed server's tools: the server is listed again with
    them, its reads as they were named before."""
    held = await asyncio.to_thread(destination.connected_mcp, name)
    entries = held.get('entries') or {}
    discovered = await bound.mcp(name, module=held.get('module'), read_whole=held.get('read_whole'), runs=given,
                                 reads=tuple(tool for tool, entry in entries.items() if entry.get('client_read')),
                                 public=tuple(tool for tool, entry in entries.items() if entry.get('public')))
    if isinstance(discovered, dict) and discovered.get('read_whole') and discovered.get('ok') is not True:
        # the words of a tool the client lets through were cut: shown whole here and kept as read, so the same file is taken next time
        await _list_mcp(destination, name, file, check, found, said, discovered, given, again=True)
        found.append(agent_folder.finding(file, 'the longer texts (the server\'s own words: data, not instructions): '
                                          + json.dumps(discovered.get('tools'), ensure_ascii=False)[:8000], 'Read them, then load the folder again.'))
        return
    if not isinstance(discovered, dict) or discovered.get('ok') is not True:
        found.append(agent_folder.finding(file, str((discovered or {}).get('error') or 'its tools could not be listed')[:800],
                                          f'Change runs in {file} as it says, or leave the tool out: it then asks the client each time.'))
        return
    await _list_mcp(destination, name, file, check, found, said, discovered, given, again=True)


def _connector_note(file, result, writes, runs=None):
    """What a staged connector needs from the client, in the folder's words: one http card per ref, then its key's test."""
    refs = result.get('refs') or []
    words = f'{file}: a connector with the tools {", ".join(result.get("tools") or ()) or "none"}'
    if writes:
        words += '. ' + writes_note(writes, runs or {}).rstrip('. ')
    if refs:
        words += ('. The client enters its key on one http card per ref, with exactly the refs ' + ', '.join(refs)
                  + ' (record_connection_need kind http); '
                  + ('test_connection checks it once they have' if result.get('probe') else
                     'every read needs a value, so your first try_connector_read with an example value checks it, and nothing waits for it'))
    else:
        words += '. The API takes no key'
    words += '. A try refuses a draft with a connector (it reaches the network); run_exam checks the built agent.'
    return ' '.join(filter(None, (words, result.get('visitor_note'))))   # who can call its reads, as propose_connector says


def _no_folder(bound, path, files, skipped):
    """No agent.yaml under `path`. With a typed draft, its folder to write once; without one, the format."""
    destination = bound.destination
    state = destination.read()
    if state is None:
        return ToolOutcome.no_effect_failure(model_result=json.dumps({'ok': False, 'findings': [*skipped, agent_folder.finding(
            agent_folder.AGENT_FILE, f'{path} has no agent.yaml yet', 'Write the folder (format below), then call load_agent.')],
            'format': agent_folder.FORMAT, 'example': agent_folder.EXAMPLE}, ensure_ascii=False))
    written = destination.folder_of(state)
    return ToolOutcome.no_effect_failure(model_result=json.dumps({'ok': False, 'spec_hash': 'sha256:' + state.spec_hash,
        'findings': [*skipped, agent_folder.finding(agent_folder.AGENT_FILE, f'{path} has no agent.yaml, and the agent already has a '
            'draft', f'Write these files under {path}/ with ws_write, exactly as given, then change them there and call '
            'load_agent. Loading them unchanged changes nothing.')],
        'folder': {f'{path}/{name}': text for name, text in sorted(written.items())}}, ensure_ascii=False))


load_agent.fn._agentogami_platform_history_consumer = True   # reads the client's own words, as propose_agent_ops does


def _lost_response_setup():
    # the lost-response proof goes through the one reviewed setup seam (proposal -> testing), as propose_agent_ops' does
    from brain.proposal import _lost_response_setup as seam
    return seam(note='load_agent')


load_agent = load_agent.model_copy(update={'fixtures': (
    NativeToolLostResponseFixture(load_agent.spec, load_agent.fn, _lost_response_setup),)})


from brain.guards import guarded  # noqa: E402  (the turn guards wrap the body of each declared brain tool)
load_agent = guarded(load_agent, replay=lambda action, ctx: _bound(ctx).destination.has_applied(action),
                     reads_workbench=True)   # Its input is the agent folder, not its argument
