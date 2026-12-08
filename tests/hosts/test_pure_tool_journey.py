"""A pure tool ships with the
build, with ONE card.

The real brain, kernel and ASGI app, with a scripted model. The client's rules are arithmetic; the brain writes a small pure tool
(typed inputs and output, standard library only, no host, key or file), runs its tests with `test_scaffold` on its own
workbench (no task to create, no card), switches it on, and the one build card shows the client that the agent gets a tool:
its name, what it computes, its inputs and output and the hash of its exact code. The client approves the build and the built
agent calls the tool, which the host runs in its own process; the export carries it.

By attack: a tool that declares a host, or whose code reaches past its arguments, gets no card-free run on the workbench
(refused by name, nothing launched, the approved-task path named), and a passing receipt for other code does not let a changed
tool into a build. Only the isolated sandbox transport is faked (it prints the trusted driver's closing line for the request's
own nonce), as in test_custom_tool_journey.py."""
import io
import json
import zipfile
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
from agentogami.capabilities.tasks.workbench import workbench_task_id
from agentogami.contracts import EffectClass, ExecResult, SpecRef
from brain import designer_ops as ops
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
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
WORDS = 'Every Monday I need last week\'s sales totals, with the numbers exactly right'
PURPOSE = 'Write the weekly sales summary. Copy every figure from week_figures; never do your own arithmetic.'


def manifest(name='week_figures', version=1, **changes):
    return {'name': name, 'version': version, 'purpose': 'Adds up revenue per channel and works out percentages of the total',
            'side_effects': False, 'secret_refs': [], 'egress': [], 'dependencies': [], 'reads': [], 'writes': [],
            'traces_to': [], **changes}


CODE = ('from decimal import Decimal, ROUND_HALF_UP\n\n\n'
        'def week_figures(revenue: str, percent_of: str | None = None) -> dict:\n'
        '    """revenue: "channel=amount" pairs, one per line. percent_of: a plain list of numbers to sum and give as\n'
        '    percentages of their own total (the general operation, for a sum the tool did not foresee)."""\n'
        '    cents = Decimal("0.01")\n'
        '    pairs = [line.split("=") for line in revenue.splitlines() if line.strip()]\n'
        '    totals = {name.strip(): Decimal(amount) for name, amount in pairs}\n'
        '    total = sum(totals.values(), Decimal(0))\n'
        '    shares = {name: str((value * 100 / total).quantize(cents, ROUND_HALF_UP)) for name, value in totals.items()}\n'
        '    result = {"total": str(total.quantize(cents, ROUND_HALF_UP)), "share_percent": shares}\n'
        '    if percent_of:\n'
        '        numbers = [Decimal(item) for item in percent_of.split()]\n'
        '        result["sum"] = str(sum(numbers, Decimal(0)))\n'
        '    return result\n')
TESTS = ('def test_totals_and_shares():\n'
         '    assert week_figures("shop=300\\nonline=100") == {"total": "400.00",\n'
         '        "share_percent": {"shop": "75.00", "online": "25.00"}}\n\n\n'
         'def test_rejects_a_bad_amount():\n    try:\n        week_figures("shop=many")\n    except Exception:\n'
         '        return\n    raise AssertionError("a bad amount was summed")\n')


def evidence(text=WORDS):
    return {'kind': 'client_words', 'text': text}


def _harness(brain_api_db, brain_client, tmp_path_factory, monkeypatch, steps, body):
    tmp = tmp_path_factory.mktemp('pt')
    edit_yaml(brain_client / 'deploy/dev.yaml', lambda raw: raw['identity']['tokens'][0].update(client_staff=True, scopes=[
        'tools.read', 'tools.execute', 'tasks.read', 'tasks.write', 'workspace.notes', 'workspace.propose',
        'workspace.build']))
    settings = settings_for(brain_api_db, tmp, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp / 'workspaces')
    secrets = key_secrets(**_secret_values())
    sandbox = configured_task_sandbox()
    launched, capture = [], {'products': products, 'brain_client': brain_client}

    def backend(self, journal, *, outputs=None, rpc=None):
        async def run(request, limits):
            principal = await outputs.authorize(request)
            ref = await journal.begin(principal, request, limits, 'agentogami-exec-' + uuid4().hex, network_mode='none')
            result = ExecResult(op_id=request.op_id, exit_code=0, stdout_excerpt='SANDBOX_TESTS_OK ' + request.argv[3] + ' 2',
                                stderr_excerpt='', truncated=False, timed_out=False, scratch_files=(), journal_ref=ref)
            await journal.finish(principal, result)
            launched.append(request)
            return result
        return SimpleNamespace(run=run)
    monkeypatch.setattr(TaskSandboxHost, 'backend', backend)
    model = CensusTransport('anthropic', steps(capture))
    capture.update(model=model, launched=launched)

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=sandbox) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                actor = capture['actor'] = (await authority.current(settings.client_id, 't1', 'u1')).principal
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://tool.test') as api:
                    async def execute(run_id):
                        [lease] = await kernel.runtime.claim('pure-tool-journey', 1)
                        assert lease.run_id == run_id
                        await kernel.runtime.execute(lease)

                    async def turn(key, *, target=False, words=WORDS):
                        path = (f"/api/workspaces/{capture['wid']}/agent/runs" if target else
                                f"/api/sessions/brain:{capture['wid']}/runs")
                        response = await api.post(path, headers=_headers(), json={'input': words, 'request_key': key})
                        assert response.status_code == 202, response.text
                        await execute(response.json()['run_id'])
                        return response.json()['run_id']

                    async def pending():
                        return (await api.get('/api/approvals', headers=_headers())).json()

                    async def approve(run_id, tool):
                        [card] = [item for item in await pending() if item['run_id'] == run_id]
                        assert card['tool'] == tool, card
                        decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                                                 json={'decision': 'approve', 'revision': card['revision']})
                        assert decided.status_code == 200, decided.text
                        await execute(run_id)
                        return card

                    wid = capture['wid'] = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    capture['workbench'] = workbench_task_id(actor.client_id, actor.tenant_id, actor.subject_id, wid)
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                        json={'selected_mode': 'work'})).status_code == 200
                    await body(SimpleNamespace(api=api, host=host, kernel=kernel, turn=turn, approve=approve,
                                               pending=pending, execute=execute), capture)
    run_async(scenario())


def _propose(name='week_figures', code=CODE, version=1, **changes):
    return ToolCall('propose_domain_tool', {'name': name, 'code': code, 'tests': TESTS,
                                            'manifest': json.dumps(manifest(name, version, **changes))})


def _test(name='week_figures', version=1):
    async def call(capture):
        return ToolCall('test_scaffold', {'task': capture['workbench'], 'name': name, 'version': version})
    return lambda capture: (lambda _: call(capture))


def _design(capture, key='module'):
    async def call(_):
        return ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': evidence()},
                                                      {'op': 'set_tool', 'module': capture[key], 'evidence': evidence()}]})
    return call


def _build(capture):
    async def call(_):
        draft = ops.loads(capture['products'].owned(capture['actor'], capture['wid']).read_file(capture['wid'], ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': capture['wid'], 'spec_hash': 'sha256:' + draft.spec_hash})
    return call


async def _operations(host, run_id):
    async with host.engine.connect() as connection:
        return (await connection.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings().all()


def test_a_pure_tool_is_tested_on_the_workbench_without_a_card_and_ships_with_the_one_build_card(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    def steps(capture):
        return [ToolCall('record_needs', {'statements': WORDS}), _propose(), Text('Proposed'),
                _test()(capture), Text('Tested'), _design(capture), Text('Drafted'), _build(capture), Text('Built'),
                ToolCall('week_figures', {'revenue': 'Harbour shop=10100\nOnline=4700', 'percent_of': '5833 1 2'}),
                Text('Revenue was 14,800.00.')]

    async def body(h, capture):
        products, wid, model = capture['products'], capture['wid'], capture['model']
        await h.turn('propose')
        proposed = json.loads(_tool_results(model, 'propose_domain_tool')[-1])
        assert proposed['ok'] is True, proposed
        module = capture['module'] = proposed['module']
        assert 'workbench' in proposed['next'] and 'create_task' not in proposed['next'], proposed['next']

        tested = await h.turn('test')
        assert await h.pending() == [], 'a pure tool\'s tests need no client card'
        assert len(capture['launched']) == 1 and capture['launched'][0].egress_hosts == (), 'one run, with no network'
        [operation] = await _operations(h.host, tested)
        assert (operation['tool'], operation['status'], operation['approval_id']) == ('test_scaffold', 'succeeded', None)
        assert operation['preconditions']['workbench'] is True and operation['preconditions']['pure'] is True
        assert (capture['brain_client'] / 'src' / module / '__init__.py').is_file(), 'registered by the engine'
        from agentogami.hosts.build_checks import custom_tool_hash
        from agentogami.hosts.trial_receipts import read_receipts
        [receipt] = read_receipts(products.store(), wid)[0]
        assert (receipt['kind'], receipt['outcome'], receipt['content_hash']) == ('custom_tool', 'passed', custom_tool_hash(module))
        assert receipt['facts'].get('pure') is True

        await h.turn('design')
        assert json.loads(_tool_results(model, 'propose_agent_ops')[-1])['ok'] is True
        built = await h.turn('build')
        [card] = [item for item in await h.pending() if item['run_id'] == built]
        assert card['tool'] == 'brain.build_agent', 'the build card is the one card'
        shown = json.loads(card['description'])
        [item] = shown['card']['checks']['items']
        assert (item['kind'], item['name'], item['state']) == ('custom_tool', 'week_figures', 'tried')
        import hashlib
        assert item['tool'] == {
            'purpose': 'Adds up revenue per channel and works out percentages of the total', 'returns': 'dict',
            'effect': 'read', 'reaches': [], 'pure': True,
            'inputs': [{'name': 'revenue', 'type': 'string', 'required': True},
                       {'name': 'percent_of', 'type': 'string', 'required': False}],
            'code_hash': 'sha256:' + hashlib.sha256(CODE.encode('utf-8')).hexdigest()}
        assert module in json.dumps(shown['design_summary']) or module in json.dumps(shown), \
            'the approval binds the manifest, which names the content-addressed module'
        await h.approve(built, 'brain.build_agent')

        ref = SpecRef.model_validate(products.store().status(wid)['spec_ref'])
        target = await h.kernel.composer._snapshot(ref)
        assert target.tools.modules == (module,)
        tools, _ = h.kernel.composer._assembled_tools(ref)
        figures = next(tool for tool in tools if tool.name == 'week_figures')
        assert figures.effect is EffectClass.READ
        await h.turn('ask', target=True)
        returned = _tool_results(model, 'week_figures')[-1]
        answer = json.loads(next(line for line in returned.splitlines() if line.startswith('{')))
        assert answer == {'result': {'total': '14800.00', 'share_percent': {'Harbour shop': '68.24', 'Online': '31.76'},
                                     'sum': '5836'}}

        # The client's export route follows Go live, and this build was never taken live
        gated = await h.api.post(f'/api/workspaces/{wid}/export', headers=_headers(),
            json={'client': 'weekly-report', 'audience': target.audience, 'channels': ['authenticated_api']})
        assert gated.status_code == 409 and 'not live yet' in gated.json()['detail'], gated.text
        # the exporter every delivery door calls (Go live, the download and the gated route) ships the tool with the build
        from agentogami.hosts.client_export import ClientExport
        data = await ClientExport(h.kernel, products).export(capture['actor'], wid, client='weekly-report',
            audience=target.audience, channels=('authenticated_api',))
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            assert yaml.safe_load(archive.read('agent.yaml'))['tools']['modules'] == [module]
    _harness(brain_api_db, brain_client, tmp_path_factory, monkeypatch, steps, body)


@pytest.mark.parametrize('changes,code,why', [
    ({'egress': ['api.example.com']}, CODE, 'network hosts (egress)'),
    ({}, 'import os\n' + CODE, 'it imports os'),
    # By what the code does; the manifest's reads/writes text is not read
    ({'reads': ['data']}, CODE + '\n\ndef peek() -> str:\n    return open("data/x.csv").read()\n', 'tool.py uses open'),
])
def test_a_tool_that_can_reach_past_its_arguments_gets_no_card_free_run(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch, changes, code, why):
    def steps(capture):
        return [ToolCall('record_needs', {'statements': WORDS}), _propose(code=code, **changes), Text('Proposed'),
                _test()(capture), Text('Refused')]

    async def body(h, capture):
        model = capture['model']
        await h.turn('propose')
        assert json.loads(_tool_results(model, 'propose_domain_tool')[-1])['ok'] is True, 'saved: its static check passed'
        tested = await h.turn('test')
        refused = _tool_results(model, 'test_scaffold')[-1]
        assert 'test_scaffold refused on the workbench' in refused and why in refused, refused
        assert 'create_task' in refused, 'the approved-task path is named'
        assert capture['launched'] == [] and await h.pending() == [], 'nothing ran and no card was made'
        assert all(row['status'] != 'succeeded' for row in await _operations(h.host, tested))
        async with h.host.engine.connect() as connection:   # recorded: the run's own stored transcript holds the refusal
            stored = (await connection.execute(select(tables.messages.c.payload).where(
                tables.messages.c.run_id == tested))).scalars().all()
        assert 'test_scaffold refused on the workbench' in json.dumps(stored), 'the refusal is kept with the run'
    _harness(brain_api_db, brain_client, tmp_path_factory, monkeypatch, steps, body)


def test_a_passing_receipt_for_other_code_does_not_let_a_changed_tool_into_a_build(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    changed = CODE.replace('"total": str(', '"total_gbp": str(')

    def steps(capture):
        return [ToolCall('record_needs', {'statements': WORDS}), _propose(), Text('v1'), _test()(capture), Text('Tested v1'),
                _propose(code=changed, version=2), Text('v2'), _design(capture, key='module_v2'), Text('Refused')]

    async def body(h, capture):
        model, products, wid = capture['model'], capture['products'], capture['wid']
        await h.turn('v1')
        capture['module'] = json.loads(_tool_results(model, 'propose_domain_tool')[-1])['module']
        await h.turn('test')
        await h.turn('v2')
        proposed = json.loads(_tool_results(model, 'propose_domain_tool')[-1])
        capture['module_v2'] = proposed['module']
        assert capture['module_v2'] != capture['module'], 'other code is another content-addressed module'
        # the draft cannot switch on code whose tests never passed: only engine-registered modules are offered
        await h.turn('design')
        assert json.loads(_tool_results(model, 'propose_agent_ops')[-1]).get('ok') is not True
        assert not (capture['brain_client'] / 'src' / capture['module_v2']).exists()
        # and the build's own check, should such a module stand in the client root (staged by hand here), finds v1's passing
        # receipt is for other code: v2 is untried, so brain.build_agent would refuse before any card
        from agentogami.hosts import build_checks
        from agentogami.hosts.custom_tools import stage
        from agentogami.hosts.trial_receipts import read_receipts
        assert [row['outcome'] for row in read_receipts(products.store(), wid)[0]] == ['passed']
        stage(capture['brain_client'], manifest(version=2), changed, proposed['approval_hash'])
        [item], _ = build_checks.draft_checks(products.store(), wid, {'spec': {'tools': {'modules': [capture['module_v2']]}}},
                                              capture['brain_client'])
        assert item['state'] == 'untried' and 'untried_before_build' in build_checks.untried_refusal([item], 0)
    _harness(brain_api_db, brain_client, tmp_path_factory, monkeypatch, steps, body)


FILE_CODE = ('import csv\n\n\n'
             'def week_figures(export: File, week: str = "") -> dict:\n'
             '    """The revenue total of one week of the weekly export."""\n'
             '    rows = [row for row in csv.DictReader(export.splitlines()) if not week or row["week"] == week]\n'
             '    return {"rows": len(rows), "revenue": sum(int(row["revenue_gbp"]) for row in rows)}\n')
FILE_TESTS = ('def test_the_real_sample_week():\n'
              '    assert week_figures(input_file("weekly_export.csv"), week="2026-10-12") == {"rows": 2, "revenue": 16600}\n\n\n'
              'def test_refuses_an_export_without_revenue():\n'
              '    try:\n        week_figures(File("week\\n2026-10-12\\n"))\n    except KeyError:\n        return\n'
              '    raise AssertionError("an export without revenue was summed")\n')


def test_a_tools_own_tests_see_the_clients_uploads_and_a_file_input_needs_no_card(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    """A tool that takes a file of the conversation (File) is pure, and its tests run on the workbench, with no card, on
    the client's real upload (input_file), which the run stages read-only under work/inputs/ as run_code's runs do."""
    def steps(capture):
        return [ToolCall('record_needs', {'statements': WORDS}),
                ToolCall('propose_domain_tool', {'name': 'week_figures', 'code': FILE_CODE, 'tests': FILE_TESTS,
                                                 'manifest': json.dumps(manifest())}), Text('Proposed'),
                _test()(capture), Text('Tested')]

    async def body(h, capture):
        uploaded = await h.api.post(f"/api/sessions/brain:{capture['wid']}/attachments", headers=_headers(),
            files=[('files', ('weekly export.csv', b'week,revenue_gbp\n2026-10-12,10100\n2026-10-12,6500\n2026-10-05,1\n',
                              'text/csv'))])
        assert uploaded.status_code == 201, uploaded.text
        await h.turn('propose')
        proposed = json.loads(_tool_results(capture['model'], 'propose_domain_tool')[-1])
        assert proposed['ok'] is True, proposed
        tested = await h.turn('test')
        assert await h.pending() == [], 'a tool with a file input is pure: its tests need no card'
        [launched] = capture['launched']
        assert 'work/inputs/weekly_export.csv' in {item.path for item in launched.files}, launched.files
        [operation] = await _operations(h.host, tested)
        assert (operation['tool'], operation['status']) == ('test_scaffold', 'succeeded')
        assert operation['preconditions']['pure'] is True
        from agentogami import custom_tools
        source = (capture['brain_client'] / 'src' / proposed['module'] / '__init__.py').read_text(encoding='utf-8')
        assert custom_tools.read_declaration(proposed['module'], source)['files'] == ['export'], 'registered with its file input'
    _harness(brain_api_db, brain_client, tmp_path_factory, monkeypatch, steps, body)
