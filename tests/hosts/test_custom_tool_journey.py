"""W7b (B1-01, B1-06, C3-01): a custom tool the brain writes for a client ships and runs in the delivered agent.

The real brain, on the real kernel and ASGI app, with a scripted model: it scaffolds a tool (`propose_domain_tool`, the
static check), the client approves a sandbox task (`create_task`) and the test run (`test_scaffold`), and the engine counts
the verdict (W4's nonce line). The passing test registers the tool as its generated module with no client card; the brain
switches it on (`propose_agent_ops set_tool`), the client approves the one build card, and the built agent calls the tool,
which the host runs in its own process. The export (code, Go live and the download all package it) carries the module.

Only the isolated sandbox transport is faked (as agentogami/testing/scaffold_registration.py does): it prints the trusted
driver's closing line for the request's own nonce. Everything else is the product's path; nothing leaves the process."""
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import yaml
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import no_network  # noqa: F401
from test_database_design_journey import _tool_results
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.contracts import EffectClass, ExecResult, SpecRef
from brain import designer_ops as ops
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.golive_credentials import needs_of_zip
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import TaskSandboxHost, configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    """These tests exercise the tool's own semantics, so they opt in to the local, unconfined runner by name
    (agentogami/testing/custom_tools_local.py); production has no runner unless a confined one is configured."""
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


pytestmark = pytest.mark.postgres
WORDS = 'Tell customers the status of their order'
PURPOSE = 'Answer questions about the status of an order.'
MANIFEST = {'name': 'lookup_order', 'version': 1, 'purpose': 'The status of one order by its number',
            'side_effects': False, 'secret_refs': [], 'egress': [], 'dependencies': [], 'reads': [], 'writes': [],
            'traces_to': []}
CODE = ('STATUS = {42: "shipped", 7: "packing"}\n\n\n'
        'def lookup_order(order_id: int) -> dict:\n'
        '    if order_id not in STATUS:\n'
        '        raise LookupError(f"no order {order_id}")\n'
        '    return {"id": order_id, "status": STATUS[order_id]}\n')   # No dunder name (`__name__`) in a tool
TESTS = ('def test_happy():\n    assert lookup_order(42)["status"] == "shipped"\n\n\n'
         'def test_rejects_an_unknown_order():\n    try:\n        lookup_order(1)\n'
         '    except LookupError:\n        return\n    raise AssertionError("an unknown order was answered")\n')


def evidence(text=WORDS):
    return {'kind': 'client_words', 'text': text}


def test_a_custom_tool_the_brain_writes_is_tested_registered_built_run_in_its_own_process_and_exported(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    tmp = tmp_path_factory.mktemp('ct')
    edit_yaml(brain_client / 'deploy/dev.yaml', lambda raw: raw['identity']['tokens'][0].update(client_staff=True, scopes=[
        'tools.read', 'tools.execute', 'tasks.read', 'tasks.write', 'workspace.notes', 'workspace.propose',
        'workspace.build']))
    settings = settings_for(brain_api_db, tmp, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp / 'workspaces')
    secrets = key_secrets(**_secret_values())
    sandbox = configured_task_sandbox()
    launched, capture = [], {}

    def backend(self, journal, *, outputs=None, rpc=None):
        async def run(request, limits):
            # the isolated transport only: what the trusted driver prints for THIS request's nonce after its two tests
            principal = await outputs.authorize(request)
            ref = await journal.begin(principal, request, limits, 'agentogami-exec-' + uuid4().hex, network_mode='none')
            result = ExecResult(op_id=request.op_id, exit_code=0, stdout_excerpt='SANDBOX_TESTS_OK ' + request.argv[3] + ' 2',
                                stderr_excerpt='', truncated=False, timed_out=False, scratch_files=(), journal_ref=ref)
            await journal.finish(principal, result)
            launched.append(request)
            return result
        return SimpleNamespace(run=run)
    monkeypatch.setattr(TaskSandboxHost, 'backend', backend)
    scope = {'goal': 'Test the order lookup tool', 'image_digest': sandbox.image_digest, 'egress_hosts': [],
             'credential_refs': [], 'package_index': None,
             'expires_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}

    async def test(_):
        return ToolCall('test_scaffold', {'task': capture['task'], 'name': 'lookup_order', 'version': 1})

    async def design(_):
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': evidence()},
                                                      {'op': 'set_tool', 'module': capture['module'], 'evidence': evidence()}]})

    async def build(_):
        draft = ops.loads(products.owned(capture['actor'], capture['wid']).read_file(capture['wid'], ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': capture['wid'], 'spec_hash': 'sha256:' + draft.spec_hash})

    model = CensusTransport('anthropic', [
        ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_domain_tool', {'name': 'lookup_order', 'code': CODE, 'tests': TESTS,
                                         'manifest': json.dumps(MANIFEST)}), Text('Scaffolded'),
        ToolCall('create_task', {'objective': 'Test the order lookup tool', 'constraints': [], 'done_criteria': [],
                                 'limits': {'spend': 1, 'max_runs': 1}, 'scope': ['read_task', 'test_scaffold'],
                                 'execution_scope': scope}), Text('Task created'),
        test, Text('Tested'), design, Text('Drafted'), build, Text('Build complete'),
        ToolCall('lookup_order', {'order_id': 42}), Text('Order 42 has shipped.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=sandbox) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                actor = capture['actor'] = (await authority.current(settings.client_id, 't1', 'u1')).principal
                brain_tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
                assert 'approve_scaffold_tool' not in {tool.name for tool in brain_tools}, \
                    'registration needs no client card: the brain has no approve_scaffold_tool'
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://tool.test') as api:
                    async def execute(run_id):
                        [lease] = await kernel.runtime.claim('custom-tool-journey', 1)
                        assert lease.run_id == run_id
                        await kernel.runtime.execute(lease)

                    async def turn(key, *, target=False, words=WORDS):
                        path = (f"/api/workspaces/{capture['wid']}/agent/runs" if target else
                                f"/api/sessions/brain:{capture['wid']}/runs")
                        response = await api.post(path, headers=_headers(), json={'input': words, 'request_key': key})
                        assert response.status_code == 202, response.text
                        await execute(response.json()['run_id'])
                        return response.json()['run_id']

                    async def approve(run_id, tool):
                        pending = (await api.get('/api/approvals', headers=_headers())).json()
                        [card] = [item for item in pending if item['run_id'] == run_id]
                        assert card['tool'] == tool, card
                        decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                                                 json={'decision': 'approve', 'revision': card['revision']})
                        assert decided.status_code == 200, decided.text
                        await execute(run_id)

                    wid = capture['wid'] = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                        json={'selected_mode': 'work'})).status_code == 200
                    await turn('scaffold')
                    proposed = json.loads(_tool_results(model, 'propose_domain_tool')[-1])
                    assert proposed['ok'] is True and proposed['module'].startswith('agentogami_tool_'), proposed
                    module = capture['module'] = proposed['module']
                    assert 'Go live cannot serve it' not in proposed['next'] and module in proposed['next']
                    assert not (brain_client / 'src' / module).exists(), 'nothing registers before the tests pass'

                    # a task's objective is the person's own words (the client asks for the test)
                    await approve(await turn('task', words=scope['goal']), 'create_task')
                    from agentogami.hosts.task_schema import tasks
                    async with host.engine.connect() as connection:
                        [task] = (await connection.execute(select(tasks))).mappings().all()
                    capture['task'] = task['task_id']
                    tested = await turn('test')
                    await approve(tested, 'test_scaffold')
                    assert len(launched) == 1, 'the tests ran once, in the task sandbox'
                    async with host.engine.connect() as connection:
                        [operation] = (await connection.execute(select(tables.operations).where(
                            tables.operations.c.run_id == tested))).mappings().all()
                    assert operation['status'] == 'succeeded'
                    # the engine registered it, with no card of its own: its module is in the client root
                    path = brain_client / 'src' / module / '__init__.py'
                    assert path.is_file()
                    [passed] = [event for event in products.store()._events(wid) if event['type'] == 'sandbox_tests_passed']
                    assert passed['payload']['module'] == module
                    # The engine's verdict is also the trial receipt the build's check reads, on the module's hash
                    from agentogami.hosts.build_checks import custom_tool_hash
                    from agentogami.hosts.trial_receipts import read_receipts
                    [receipt] = read_receipts(products.store(), wid)[0]
                    assert (receipt['kind'], receipt['outcome'], receipt['content_hash'], receipt['run_id']) == (
                        'custom_tool', 'passed', custom_tool_hash(module), tested)
                    # A run on an approved task, with its card, is never recorded as pure
                    assert receipt['facts']['pure'] is False, receipt['facts']
                    pending =(await api.get('/api/approvals', headers=_headers())).json()
                    assert pending == [], 'no client card for the tool itself'

                    await turn('design')
                    designed = json.loads(_tool_results(model, 'propose_agent_ops')[-1])
                    assert designed['ok'] is True, designed
                    await approve(await turn('build'), 'brain.build_agent')
                    ref = SpecRef.model_validate(products.store().status(wid)['spec_ref'])
                    target = await kernel.composer._snapshot(ref)
                    assert target.tools.modules == (module,) and target.instructions == PURPOSE
                    tools, _ = kernel.composer._assembled_tools(ref)
                    lookup = next(tool for tool in tools if tool.name == 'lookup_order')
                    assert lookup.effect is EffectClass.READ and set(lookup.input_model.model_fields) == {'order_id'}

                    # the built agent calls the tool; the host runs the code in its own process
                    await turn('customer', target=True)
                    returned = _tool_results(model, 'lookup_order')[-1]
                    answer = json.loads(next(line for line in returned.splitlines() if line.startswith('{')))
                    assert answer == {'result': {'id': 42, 'status': 'shipped'}}

                    # The client's export route follows Go live's quality gate, and this build was never self-tested
                    gated = await api.post(f'/api/workspaces/{wid}/export', headers=_headers(),
                        json={'client': 'orders-agent', 'audience': target.audience, 'channels': ['authenticated_api']})
                    assert gated.status_code == 409 and 'not live yet' in gated.json()['detail'], gated.text
                    # the export every delivery door packages (Go live, the download and the gated route call this exporter)
                    from agentogami.hosts.client_export import ClientExport
                    data = await ClientExport(kernel, products).export(actor, wid, client='orders-agent',
                        audience=target.audience, channels=('authenticated_api',))
                    exported = SimpleNamespace(content=data)
                    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
                        assert archive.read(f'src/{module}/__init__.py') == path.read_bytes()
                        agent = yaml.safe_load(archive.read('agent.yaml'))
                        report = json.loads(archive.read('export-report.json'))
                    assert agent['tools']['modules'] == [module]
                    assert report['structural_ok'] is True, report['check']
                    assert [item['module'] for item in report['inventory']['custom_tools']] == [module]
                    assert needs_of_zip(exported.content) == (), 'a custom tool needs no credential'
    run_async(scenario())
