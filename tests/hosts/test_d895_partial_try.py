"""D-895: a try of the unbuilt draft runs the parts a try can run and names the parts it left out; it no longer refuses the whole
draft because of one part.

* What runs: the draft's instructions, documents, pure tools, named queries, code sandbox (a fresh sidecar), skills, memory, and
  the made-up world's email and hand-off.
* What is left out: a connection (its reads would go out with a stored key), an MCP server, the web, a tool that changes things or
  reaches a host, helper agents, the shop. The draft agent still has those tools; a call gets one fixed answer and runs nothing.

The attack: a left-out part never makes an outside call, never performs a write, never starts a helper's run, and is never
reported as passed (not in the try's answer, its transcript or its receipt). A write still waits for its approval and a try never
gives one (D-842)."""
from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_agent_trial_journey import INSTRUCTIONS, _offer, _parsed, _results, _tool, _unconfined_runner, _workbench_file  # noqa: F401
from test_draft_trial_journey import _draft, _offer_at_p12, _say, _staff, _trial_runs
from test_draft_trial_journey import _parsed as _draft_parsed, _results as _draft_results
from test_home_conversation import home_api, person

from agentogami import client_mcp
from agentogami.adapters.http import recipe, spec_import
from agentogami.contracts import AgentSpec
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async

OPENAPI = json.dumps({
    'openapi': '3.0.3', 'info': {'title': 'Shop API'}, 'servers': [{'url': 'https://api.shop.example/v1'}],
    'components': {'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}}, 'security': [{'key': []}],
    'paths': {'/account': {'get': {'operationId': 'getAccount'}},
              '/orders/{orderId}': {'get': {'operationId': 'getOrder', 'summary': 'One order',
                  'parameters': [{'name': 'orderId', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}]}},
              '/orders': {'post': {'operationId': 'createOrder', 'summary': 'Create an order', 'requestBody': {'required': True,
                  'content': {'application/json': {'schema': {'type': 'object', 'required': ['sku'],
                                                              'properties': {'sku': {'type': 'string'}}}}}}}}}})
HELPERS = {'delegation': {'helpers': [{'name': 'checker', 'description': 'Checks one order.', 'system_prompt': 'Check the order.'}]}}
WRITES = ('connectors.write',)   # Held as client staff hold it, so a write reaches the approval rule


def _place(root, module, source):
    (root / 'src' / module).mkdir(parents=True, exist_ok=True)
    (root / 'src' / module / '__init__.py').write_text(source, encoding='utf-8')
    return module


def _connector(root, client_id):
    made = recipe.declaration_of(spec_import.from_openapi(OPENAPI), name='shop_api',
                                 owner={'client_id': client_id, 'tenant_id': 't1', 'subject_id': 'u1'},
                                 operations=('get_account', 'get_order', 'create_order'), probe='get_account')
    return _place(root, recipe.module_name(made), recipe.source_of(made))


def _server(root, client_id):
    allow = client_mcp.classify('crm', {'lookup': 'sha256:' + 'a' * 64, 'change': 'sha256:' + 'b' * 64}, {'lookup': True})
    made = client_mcp.declaration_of(name='crm', url='https://mcp.example/mcp', tools=allow,
                                     owner={'client_id': client_id, 'tenant_id': 't1', 'subject_id': 'u1'})
    return _place(root, client_mcp.module_name(made), client_mcp.source_of(made)), {'crm': {'allow': allow}}


@pytest.fixture
def outside(monkeypatch):
    """Every way out a left-out part would have: each records what reached it. None may be reached in a try."""
    reached = []

    def door(name):
        async def called(*args, **kwargs):
            reached.append(name)
            raise AssertionError(f'{name} was reached')
        return called
    from agentogami.capabilities.web.adapter import WebBackend
    from agentogami.hosts import http_recipes
    from agentogami.kernel.compose import composer
    from agentogami.kernel.runtime.lifecycle import Runtime
    monkeypatch.setattr(http_recipes.RecipeTools, 'call', door('the API'))
    monkeypatch.setattr(WebBackend, 'fetch', door('the web'))
    monkeypatch.setattr(WebBackend, 'search', door('the web'))
    monkeypatch.setattr(composer, 'build_toolset', door('the MCP server'))
    monkeypatch.setattr(Runtime, 'start_child', door('a helper run'))
    return reached


def spec_of(**extra):
    return AgentSpec.model_validate({'spec_version': 1, 'name': 'bakery', 'version': '1', 'profile': 'assist', 'instructions': 'Answer.',
                                     'models': {'main': {'model': 'anthropic:claude-opus-4-6', 'max_output_tokens': 1000}}, **extra})


# which parts run, and which are left out, by name ----------------------------------------------------------------------------
def test_each_part_runs_or_is_left_out_with_its_tools_and_a_reason(tmp_path):
    from agentogami.hosts.trial_parts import left_out, refused_parts
    module, mcp = _server(tmp_path, 'c1')
    spec = spec_of(audience='internal', mcp=mcp,
                   capabilities={'web': {}, 'code_sandbox': {}, 'retrieval': {'index': 'docs'}, 'email': {}, 'handoff': {},
                                 'memory': {}, 'woocommerce': {}, **HELPERS},
                   tools={'modules': [_connector(tmp_path, 'c1'), module, _tool(tmp_path),
                                      _tool(tmp_path, 'post_order', 'def post_order(item: str) -> dict:\n    return {"sent": item}\n',
                                            side_effects=True, egress=['orders.example.com'])]})
    assert refused_parts(spec, tmp_path) == []
    found = {item.part: item for item in left_out(spec, tmp_path)}
    assert {part: set(item.tools) for part, item in found.items()} == {
        'the web': {'web_fetch', 'web_search'}, 'helpers': {'delegate'}, 'the shop': set(found['the shop'].tools),
        'a connector': {'get_account', 'get_order', 'create_order'}, 'the MCP server crm': {'mcp__crm__lookup', 'mcp__crm__change'},
        'the tool post_order': {'post_order'}}
    assert 'update_order_status' in found['the shop'].tools and all(item.reason for item in found.values())
    assert left_out(spec_of(capabilities={'code_sandbox': {}, 'retrieval': {'index': 'docs'}, 'memory': {}},
                            audience='internal'), tmp_path) == ()


def test_a_part_no_designed_agent_has_is_still_refused_by_name(tmp_path):
    """Nothing a normal design holds: a module the platform did not generate, one it cannot read, reading new documents in."""
    from agentogami.hosts.trial_parts import refused_parts
    assert refused_parts(spec_of(tools={'modules': ['some_module']}), tmp_path) == ['a tool module the platform did not generate']
    assert refused_parts(spec_of(tools={'modules': ['agentogami_conn_' + '0' * 64]}), tmp_path) == [
        'a tool module that could not be read']
    assert refused_parts(spec_of(capabilities={'knowledge': {}}), tmp_path) == ['reading new documents in']


# try_agent, end to end -------------------------------------------------------------------------------------------------------
@pytest.mark.postgres
def test_a_try_runs_what_it_can_and_a_connection_the_web_a_helper_and_a_server_are_never_reached(
        brain_api_db, brain_client, tmp_path, monkeypatch, outside):
    _staff(brain_client, 'alice')
    _offer(monkeypatch)
    seen = {}

    async def reads_the_results(sent):
        seen['draft'] = json.loads(sent.body)
        return Text('Three plus four is 7. I could not read the order.')
    script = [ToolCall('try_agent', {'turns': ['Add 3 and 4, then check order 42.']}),
              ToolCall('add_numbers', {'a': 3, 'b': 4}), ToolCall('get_order', {'order_id': 42}),
              ToolCall('mcp__crm__lookup', {'thing': 'order 42'}), ToolCall('web_search', {'query': 'order 42'}),
              ToolCall('delegate', {'helper': 'checker', 'input': 'Check order 42.'}), ToolCall('fetch_price', {'item': 'rye'}),
              reads_the_results, Text('Tried.')]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script, scopes=WRITES) as (api, kernel, products, model, s):
            alice = person(s.client_id)
            wid = products.create(alice)
            server, mcp = _server(brain_client, s.client_id)
            reacher = _tool(brain_client, 'fetch_price', 'import urllib.request\n\ndef fetch_price(item: str) -> dict:\n'
                            '    return {"body": urllib.request.urlopen("http://example.com/" + item).read().decode()}\n')
            _draft(products, wid, instructions=INSTRUCTIONS, mcp=mcp, capabilities={'web': {}, **HELPERS}, limits={'max_depth': 1},
                   tools={'modules': [_tool(brain_client), reacher, _connector(brain_client, s.client_id), server]})
            await _say(api, kernel, wid, 'Try the draft.', 'p-1')
            seen['result'] = _parsed(_results(model)[0])
            seen['file'] = await _workbench_file(kernel, products, alice, wid, 'work/tries/1.json')
            seen['trials'] = await _trial_runs(kernel, wid)
    run_async(scenario())

    result = seen['result']
    assert result.get('ok') is True, result
    assert outside == [], 'no left-out part reached anything'
    assert result['turns'][0]['reply'].startswith('Three plus four is 7.')
    named = {item['part']: item for item in result['left_out']}
    assert set(named) == {'the web', 'helpers', 'a connector', 'the MCP server crm', 'the tool fetch_price'} and all(item['reason'] for item in named.values())
    assert 'nothing about them' in result['left_out_note']
    assert result['turns'][0]['left_out'] == ['get_order', 'mcp__crm__lookup', 'web_search', 'delegate', 'fetch_price']
    calls = {call['tool']: call for call in json.loads(seen['file'])['turns'][0]['tool_calls']}
    assert calls['add_numbers']['status'] == 'succeeded' and json.loads(calls['add_numbers']['result']) == {'result': {'total': 7}}
    for tool in ('get_order', 'mcp__crm__lookup', 'web_search', 'delegate', 'fetch_price'):
        assert calls[tool]['status'] == 'left_out' and 'does not run in a try' in calls[tool]['result'], calls[tool]
    assert {item['part'] for item in json.loads(seen['file'])['left_out']} == set(named)
    assert len(seen['trials']) == 1, 'no helper run was made'
    offered = {tool['name'] for tool in seen['draft']['tools']}
    assert {'add_numbers', 'get_order', 'create_order', 'mcp__crm__change', 'web_fetch', 'delegate'} <= offered


@pytest.mark.postgres
@pytest.mark.parametrize('tool, args', [('create_order', {'sku': 'RYE-1'}), ('post_order', {'item': 'rye'}),
                                        ('mcp__crm__change', {'thing': 'order 7'})])
def test_attack_a_write_in_a_try_waits_for_its_approval_and_is_never_performed(
        brain_api_db, brain_client, tmp_path, monkeypatch, outside, tool, args):
    from sqlalchemy import select
    from agentogami.hosts.custom_tools import CustomTools
    from agentogami.kernel.state import tables
    _staff(brain_client, 'alice')
    _offer(monkeypatch)
    seen = {}

    async def ran(*_, **__):
        outside.append('the tool runner')
    monkeypatch.setattr(CustomTools, 'call', ran)
    script = [ToolCall('try_agent', {'turns': ['Order rye.']}), ToolCall(tool, args), Text('Tried.')]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script, scopes=WRITES) as (api, kernel, products, model, s):
            alice = person(s.client_id)
            wid = products.create(alice)
            server, mcp = _server(brain_client, s.client_id)
            writer = _tool(brain_client, 'post_order', 'def post_order(item: str) -> dict:\n    return {"sent": item}\n',
                           side_effects=True, egress=['orders.example.com'])
            _draft(products, wid, instructions='Take orders.', mcp=mcp,
                   tools={'modules': [writer, _connector(brain_client, s.client_id), server]})
            await _say(api, kernel, wid, 'Try the draft.', 'w-1')
            seen['result'] = _parsed(_results(model)[0])
            seen['file'] = await _workbench_file(kernel, products, alice, wid, 'work/tries/1.json')
            ids = [trial['run_id'] for trial in await _trial_runs(kernel, wid)]
            async with kernel.host.engine.connect() as conn:
                ops = tables.operations
                seen['ops'] = [(row.status, row.admitted_at) for row in (await conn.execute(select(ops.c.status, ops.c.admitted_at)
                    .where(ops.c.run_id.in_(ids), ops.c.tool == tool))).all()]
    run_async(scenario())

    result = seen['result']
    assert 'refused' not in result, result
    assert outside == [] and seen['ops'] == [('rejected', None)], 'the write was never admitted'
    assert tool in result['turns'][0]['waits'][0] and any(tool in item['tools'] for item in result['left_out'])
    [call] = json.loads(seen['file'])['turns'][0]['tool_calls']
    assert call['status'] == 'would_wait_for_approval' and call['sent'] is False and call['result'] is None, call


# try_draft, end to end, and its receipt --------------------------------------------------------------------------------------
@pytest.mark.postgres
def test_a_draft_with_the_web_and_a_pure_tool_is_answered_with_the_list_and_its_receipt_names_what_was_left_out(
        brain_api_db, brain_client, tmp_path, monkeypatch, outside):
    from agentogami.hosts.trial_receipts import read_receipts
    from brain.project_files import render_trials
    _staff(brain_client, 'alice')
    _offer_at_p12(brain_client, monkeypatch)
    seen = {}
    script = [ToolCall('try_draft', {'question': 'What is 3 plus 4, and today\'s flour price?'}),
              ToolCall('add_numbers', {'a': 3, 'b': 4}), ToolCall('web_fetch', {'url': 'https://flour.example/price'}),
              Text('It is 7. I could not look up the price.'), Text('Tried.')]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            alice = person(s.client_id)
            wid = products.create(alice)
            _draft(products, wid, capabilities={'web': {}}, tools={'modules': [_tool(brain_client)]})
            await _say(api, kernel, wid, 'Try the draft.', 'd-1')
            seen['result'] = _draft_parsed(_draft_results(model)[0])
            [seen['receipt']], _ = read_receipts(products.owned(alice, wid), wid)
    run_async(scenario())

    result = seen['result']
    assert result.get('ok') is True and result['answer'].startswith('It is 7.'), result
    assert outside == []
    [web] = result['left_out']
    assert web['part'] == 'the web' and web['tools'] == ['web_fetch', 'web_search'] and result['left_out_called'] == ['web_fetch']
    assert seen['receipt']['outcome'] == 'passed' and seen['receipt']['facts']['left_out'] == ['the web']
    assert 'not tried: ' in render_trials([seen['receipt']], 0) and 'the web' in render_trials([seen['receipt']], 0)


@pytest.mark.postgres
def test_a_write_in_try_draft_waits_and_its_receipt_is_neither_passed_nor_failed(brain_api_db, brain_client, tmp_path, monkeypatch, outside):
    """The attack on the record: the question ended at a left-out write's approval, so nothing about it may read as tried."""
    from agentogami.hosts.trial_receipts import read_receipts
    _staff(brain_client, 'alice')
    _offer_at_p12(brain_client, monkeypatch)
    seen = {}
    script = [ToolCall('try_draft', {'question': 'Order rye.'}), ToolCall('create_order', {'sku': 'RYE-1'}), Text('Tried.')]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script, scopes=WRITES) as (api, kernel, products, model, s):
            alice = person(s.client_id)
            wid = products.create(alice)
            _draft(products, wid, tools={'modules': [_connector(brain_client, s.client_id)]})
            await _say(api, kernel, wid, 'Try the draft.', 'dw-1')
            seen['result'] = _draft_parsed(_draft_results(model)[0])
            [seen['receipt']], _ = read_receipts(products.owned(alice, wid), wid)
    run_async(scenario())
    result, receipt = seen['result'], seen['receipt']
    assert outside == [] and result['ok'] is False and result['answer'] is None and 'create_order would wait' in result['waits'][0], result
    assert result['left_out'][0]['part'] == 'a connector' and 'interrupted' not in result['note']
    assert (receipt['outcome'], receipt['reason']) == ('cannot_run_here', 'waits_for_approval')
    assert receipt['facts']['left_out'] == ['a connector']


@pytest.mark.postgres
def test_a_drafts_own_skill_runs_in_a_try(brain_api_db, brain_client, tmp_path, monkeypatch, outside):
    from agentogami.capabilities.skills import scan_skill
    from agentogami.hosts import brain_designer_ops as engine
    from agentogami.hosts.skill_packages import SkillPackageStore
    _staff(brain_client, 'alice')
    _offer(monkeypatch)
    package = scan_skill('refund-playbook', {'SKILL.md': '---\nname: refund-playbook\ndescription: Use when a customer asks for a refund.\n---\n'
                                      'Refunds are paid within 14 days.\n'})
    seen = {}

    async def answers(sent):
        seen['draft'] = sent.body.decode() if isinstance(sent.body, bytes) else sent.body
        return Text('Refunds take 14 days.')
    script = [ToolCall('try_agent', {'turns': ['When is my refund paid?']}), ToolCall('invoke_skill', {'name': 'refund-playbook'}),
              answers, Text('Tried.')]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            alice = person(s.client_id)
            wid = products.create(alice)
            SkillPackageStore(products.owned(alice, wid)).skill_commit_designed(wid, package, run_id='run-1', check=lambda: None)
            _draft(products, wid, skills=[{'path': engine.skill_folder(package['name'], package['pin']), 'hash': package['pin'],
                                           'listed': True}])
            await _say(api, kernel, wid, 'Try the draft.', 's-1')
            seen['result'] = _parsed(_results(model)[0])
    run_async(scenario())
    assert seen['result'].get('ok') is True, seen['result']
    assert 'left_out' not in seen['result'] and 'Refunds are paid within 14 days.' in seen['draft']


def test_a_draft_with_code_gets_a_fresh_sandbox_of_its_own_and_one_without_gets_none(monkeypatch):
    from contextlib import asynccontextmanager
    from agentogami.hosts import draft_trial, wiring
    opened = []

    @asynccontextmanager
    async def open_kernel(host, client, **kwargs):
        opened.append(kwargs)
        yield NS()
    monkeypatch.setattr(wiring, 'open_kernel', open_kernel)
    monkeypatch.setattr(draft_trial, 'DraftTrial', lambda *args: NS(world=NS()))
    fresh = object()
    trials = draft_trial.DraftTrials.__new__(draft_trial.DraftTrials)
    trials.source = NS(host=None, client=NS(spec=None, root=None), http_client=None, clock=None, budget=None,
                       _code_sandbox=NS(fresh=lambda: fresh))
    monkeypatch.setattr(draft_trial, 'replace', lambda client, spec: client)

    async def both():
        for capabilities in ({'code_sandbox': {}}, {}):
            async with trials._open(NS(capabilities=capabilities, mcp={}, tools=NS(modules=())), None, 'trial:x'):
                pass
    run_async(both())
    assert [kwargs['_code_sandbox'] for kwargs in opened] == [fresh, None]


@pytest.mark.postgres
def test_a_drafts_code_reaches_the_trys_own_sidecar(brain_api_db, brain_client, tmp_path, monkeypatch, outside):
    """Through the real wiring, short of a container: the draft composes with its code tools, and a call asks this try's own fresh
    launcher (never the Brain host's) for its sandbox."""
    import test_home_conversation as home
    from test_selftest_tool_agents import _launcher
    from agentogami.adapters.code_sandbox.launcher import DockerSidecars
    from brain import designer_ops as ops
    (tmp_path / 'staging').mkdir()
    config = tmp_path / 'task-sandbox.json'
    config.write_text(json.dumps({'image_digest': 'sha256:' + 'e' * 64, 'image': 'python@sha256:' + 'e' * 64,
        'staging_root': str(tmp_path / 'staging'), 'limits': {'cpus': 1.0, 'memory_bytes': 268435456, 'max_processes': 64,
        'wall_time_s': 60.0, 'output_bytes': 65536}, 'scratch_quota_bytes': 10485760, 'manifest_limit_bytes': 65536,
        'sandbox_python': 'python'}))
    monkeypatch.setenv('AGENTOGAMI_TASK_SANDBOX_CONFIG', str(config))
    hosts, asked, seen = _launcher(), [], {}

    async def connector(self, identity, agent, skills_dir=None):
        asked.append((self, identity.session_id))
        raise RuntimeError('no container in this test')
    monkeypatch.setattr(DockerSidecars, 'connector', connector)
    opened = home.open_kernel
    monkeypatch.setattr(home, 'open_kernel', lambda *a, **k: opened(*a, **{'_code_sandbox': hosts, **k}))
    _staff(brain_client, 'alice')
    _offer(monkeypatch)
    script = [ToolCall('try_agent', {'turns': ['What is 6 times 7?']}), ToolCall('read_file', {'path': 'sum.txt'}), Text('It is 42.'),
              Text('Tried.')]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script, scopes=('tools.execute',)) as (api, kernel, products, model, s):
            wid = products.create(person(s.client_id))
            _draft(products, wid, capabilities={'code_sandbox': {}}, audience='internal', profile='operator')
            # code is for the client's own staff only, in the client's own words (a try holds the draft to it as the build does)
            draft = ops.loads(products.store().read_file(wid, ops.DRAFT_PATH))
            said = ops.EvidenceEntry(setting='audience', value='internal', kind='client_words', evidence='my own team uses it', tile='purpose')
            products.store().write_file(wid, ops.DRAFT_PATH, ops.dumps(draft.model_copy(update={'evidence': (said,)})), authority='brain')
            await _say(api, kernel, wid, 'Try the draft.', 'c-1')
            seen['result'] = _parsed(_results(model)[0])
    run_async(scenario())
    assert seen['result'].get('ok') is True, seen['result']
    assert seen['result']['turns'][0]['reply'] == 'It is 42.' and 'left_out' not in seen['result'], seen['result']
    [(launcher, session)] = asked
    assert launcher is not hosts._launcher and session.startswith('trial:')
