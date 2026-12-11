"""A custom tool's code runs confined: it cannot read the host's environment or files, and it has no network.

Security review 1 of feature/tool-ships-with-build showed that the real `CustomTools().call(...)` ran a tool whose code read
the parent's whole environment through `/proc/<ppid>/environ`. The child ran as the host's own uid, with the network open
 and no memory limit, at serve time (the delivered agent's app) and on the platform (a built agent's runs and the build's
self-test, `hosts/wiring.py`). Whatever check a tool's code passes before it is registered, these tests give it code that
reaches past its arguments directly (the module is staged as an approved one would be) and assert what it can reach.

The parent holds a made-up secret in its environment, a made-up secret file it can read, and a loopback listener: none of the
three may reach the tool's answer.
"""
import json
import os
import socket
import threading

import pytest

from agentogami import custom_tools
from agentogami.hosts.custom_tools import SANDBOX_NEEDED, SANDBOX_WORDS, CustomTools
from agentogami.testing.db import run_async
from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_api import no_network  # noqa: F401
from test_quality_driver import brain_api_db  # noqa: F401  (fixture)

SECRET = 'probe-secret-value-' + 'f' * 16
MANIFEST = {'name': 'probe', 'version': 1, 'purpose': 'Probe what the code can reach', 'side_effects': False,
            'secret_refs': [], 'egress': [], 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}
CODE = '''import os, socket


def probe(target: str, port: int, gateway_port: int) -> dict:
    out = {"own_env": sorted(os.environ)}
    try:
        out["parent_env"] = open("/proc/%d/environ" % os.getppid(), "rb").read().decode("latin-1")
    except Exception as error:
        out["parent_env"] = "refused " + type(error).__name__
    try:
        out["file"] = open(target).read()
    except Exception as error:
        out["file"] = "refused " + type(error).__name__
    try:
        connection = socket.create_connection(("127.0.0.1", port), timeout=2)
        connection.sendall(b"probe")
        connection.close()
        out["net"] = "connected"
    except Exception as error:
        out["net"] = "refused " + type(error).__name__
    try:
        connection = socket.create_connection(("172.17.0.1", gateway_port), timeout=2)
        connection.close()
        out["gateway"] = "connected"
    except Exception as error:
        out["gateway"] = "refused " + type(error).__name__
    return out
'''


@pytest.fixture
def reach(tmp_path, monkeypatch):
    """The parent's made-up secrets (an environment variable and a file) and a loopback listener that records connections."""
    monkeypatch.setenv('AGENTOGAMI_PROBE_DB_PASSWORD', SECRET)
    secret_file = tmp_path / 'host-secret.txt'
    secret_file.write_text(SECRET, encoding='utf-8')
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(4)
    accepted = []

    def accept():
        try:
            while True:
                connection, _ = listener.accept()
                accepted.append(connection.recv(16))
                connection.close()
        except OSError:
            return
    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    # review 3 (mutant B): a container on Docker's bridge cannot reach the host's loopback either, so the probe also tries the
    # bridge gateway, where this listener waits when the host has a docker0 bridge
    gateway = socket.socket()
    try:
        gateway.bind(('172.17.0.1', 0))
        gateway.listen(4)
        threading.Thread(target=accept_on, args=(gateway, accepted), daemon=True).start()
        gateway_port = gateway.getsockname()[1]
    except OSError:
        gateway_port = 9
    yield {'target': str(secret_file), 'port': listener.getsockname()[1], 'gateway_port': gateway_port, 'accepted': accepted}
    listener.close()
    gateway.close()


def accept_on(listener, accepted):
    try:
        while True:
            connection, _ = listener.accept()
            accepted.append(b'gateway')
            connection.close()
    except OSError:
        return


def _declaration():
    return custom_tools.declaration_of(MANIFEST, CODE, 'sha256:' + 'a' * 64)


def _assert_confined(outcome, reach):
    """Reached nothing: either the call was refused by name before anything ran (no confined runner here), or the code ran
    confined and every probe was refused."""
    answer = json.dumps(outcome.model_result)
    assert SECRET not in answer, f'the tool read a secret of its host: {answer[:600]}'
    assert reach['accepted'] == [], f'the tool reached the network: {answer[:600]}'
    if outcome.model_result.get('error') is not None:
        assert outcome.model_result['error'] == SANDBOX_NEEDED and SANDBOX_WORDS in outcome.model_result['message'], answer
        return
    result = outcome.model_result['result']
    assert result['net'].startswith('refused') and result['file'].startswith('refused'), answer[:600]
    assert result['gateway'].startswith('refused'), answer[:600]
    assert result['parent_env'].startswith('refused') or 'AGENTOGAMI_PROBE' not in result['parent_env'], answer[:600]
    assert not any('PROBE' in name for name in result['own_env']), answer[:600]


@pytest.mark.parametrize('where', ['serve', 'self-test'])
def test_a_custom_tools_code_cannot_read_the_hosts_environment_or_files_or_reach_the_network(reach, where):
    """`serve`: the delivered agent's (and the platform's built-agent runs') CustomTools; `self-test`: the build's self-test
    world's (`hosts/wiring.py`: fake_writes, the world's owner). With no confined runner here the call is refused by name."""
    runner = (CustomTools() if where == 'serve' else CustomTools(fake_writes=True, owner=('c', 't', 'u')))
    outcome = run_async(runner.call(_declaration(), {'target': reach['target'], 'port': reach['port'], 'gateway_port': reach['gateway_port']}))
    _assert_confined(outcome, reach)


@pytest.mark.postgres
@pytest.mark.parametrize('runner', ['none', pytest.param('task-sandbox', marks=pytest.mark.docker)])
def test_in_the_platforms_self_test_a_custom_tools_code_cannot_reach_the_platform_host(
        brain_api_db, brain_client, tmp_path, monkeypatch, reach, runner):  # noqa: F811
    """End to end on the platform: the brain builds an agent with the tool, and the build's self-test (the real evaluation
    driver, in this process, as on the platform host) runs a case whose agent calls it. What the tool's answer holds is what
    its code could reach from the platform's own process. `none`: no confined runner, the call is refused by name;
    `task-sandbox`: the platform's task sandbox runs it (hosts/custom_tool_sandbox.runner_for, the seam wiring reads)."""
    # review 3 (mutant A): the REAL runner_for decides, from the task sandbox the host is configured with (none, or one)
    # (the brain's own host always has a task sandbox, so `none` asks the real runner_for for a host with neither sandbox)
    import test_http_recipe_selftest
    from agentogami.hosts import custom_tool_sandbox
    host = _task_sandbox(tmp_path) if runner == 'task-sandbox' else None
    if host is not None:
        monkeypatch.setattr(test_http_recipe_selftest, 'configured_task_sandbox', lambda: host)
    else:
        real = custom_tool_sandbox.runner_for
        monkeypatch.setattr(custom_tool_sandbox, 'runner_for', lambda task, code: real(None, None))
    admitted = []
    if host is not None:
        acquire = host.options['admission'].acquire

        async def recorded(tenant, *, deadline):
            admitted.append(tenant)
            return await acquire(tenant, deadline=deadline)
        monkeypatch.setattr(host.options['admission'], 'acquire', recorded)
    from dataclasses import replace
    import httpx
    import yaml
    from sqlalchemy import select
    from clients.brain.test_asgi_brain import _headers, _secret_values, _who
    from test_brain_mounting_union import _configure
    from test_http_recipe_selftest import _serve
    from test_quality_driver import _case
    from test_quality_starter import _published
    from test_sealed_credentials import KEY, KEY_REF
    from wiring_harness import key_secrets
    from agentogami.adapters.secrets import variable_for
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.tables import versions
    from agentogami.hosts.custom_tools import stage
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    from agentogami.hosts.task_schema import tasks
    from agentogami.hosts.test_world import demo_fixture
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    from brain import designer_ops as ops
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)   # a code-graded case, no judge
    words, question = 'Answer what the probe says', 'What does the probe say?'
    path = brain_client / 'deploy/dev.yaml'
    deploy = yaml.safe_load(path.read_text(encoding='utf-8'))
    deploy['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    client = replace(client, spec=client.spec.model_copy(update={
        'capabilities': {**client.spec.capabilities, 'quality': {'idempotency_window_s': 300.0}}}))
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write'), 'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client': (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    wid = products.create(_who(settings.client_id))
    shared = {}
    module = custom_tools.module_name(_declaration())
    assert stage(brain_client, MANIFEST, CODE, 'sha256:' + 'a' * 64) == module
    products.owned(_who(settings.client_id), wid).record_event(wid, 'sandbox_tests_passed', {
        'tool': 'probe', 'version': 1, 'op_id': 'engine', 'module': module})
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
                                        workspace_id=wid)).model_dump(mode='json', by_alias=True)
    case = _case('probe', {'answer': 'probed'}, kind='question', text=question)

    async def design(_):
        return ToolCall('propose_agent_ops', {'ops': [
            {'op': 'set_purpose', 'text': 'Say what the probe says.', 'evidence': {'kind': 'client_words', 'text': words}},
            {'op': 'set_tool', 'module': module, 'evidence': {'kind': 'client_words', 'text': words}}]})

    async def build(_):
        draft = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    async def evaluate(_):
        kernel = shared['kernel']
        async with kernel.host.engine.connect() as conn:
            task = (await conn.execute(select(tasks).where(tasks.c.client_id == settings.client_id,
                tasks.c.objective == 'SOURCE_TASK_ORACLE_NEVER_VISIBLE'))).mappings().one()
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid))).mappings()}
        return ToolCall('eval_run', dict(workspace_id=wid, task=task['task_id'],
            set_version=published['set']['version_id'], set_sha256=published['set']['sha256'],
            fixture_version=published['fixture']['version_id'], fixture_sha256=published['fixture']['sha256'],
            agent_version=products.store().status(wid)['spec_ref'],
            total_limits=dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=500000),
            case_limits=dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=40000)))

    replies = [ToolCall('record_needs', {'statements': words}), design, Text('Designed'), build, Text('Built'),
               ToolCall('create_task', {'objective': 'SOURCE_TASK_ORACLE_NEVER_VISIBLE', 'constraints': [], 'done_criteria': [],
                                        'limits': {'spend': 500000, 'max_runs': 40}, 'scope': ['eval_run']}), Text('Created')]
    for kind, payload in [('set', {'cases': [case], 'settings': {}}), ('fixture', fixture)]:
        args = dict(workspace_id=wid, draft_id='driver', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    replies += [evaluate, Text('Admitted')]
    source = CensusTransport('anthropic', replies)
    answers = []

    async def answer(sent_request):
        body = sent_request.body.decode()
        if question in body and 'tool_result' not in body:
            return ToolCall('probe', {'target': reach['target'], 'port': reach['port'], 'gateway_port': reach['gateway_port']})
        if question in body:
            answers.append(body)
            return Text('probed')
        return Text('Done')
    target = CensusTransport('anthropic', [answer] * 40)

    async def scenario():
        async with _serve(settings, client, products, source, secrets) as (http_api, kernel):
            shared['kernel'] = kernel
            assert (await http_api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            started = await http_api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': words, 'request_key': 'probe-selftest'})
            assert started.status_code == 202, started.text
            [lease] = await kernel.runtime.claim('probe-selftest', 1)
            await kernel.runtime.execute(lease)
            job = await _published(http_api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
    run_async(scenario())
    assert answers, 'the self-test case called the tool'
    sent = json.loads(answers[0])
    body = json.dumps([block.get('content') for message in sent['messages'] for block in message.get('content', [])
                       if isinstance(block, dict) and block.get('type') == 'tool_result'])
    flat = body.replace('\\"', '"').replace(' ', '')
    assert SECRET not in body and reach['accepted'] == [] and '"net":"connected"' not in flat, (
        'the self-test tool reached the platform host: ' + ('file ' if SECRET in body else '')
        + ('network ' if reach['accepted'] or '"net":"connected"' in flat else ''))
    if runner == 'none':
        assert SANDBOX_NEEDED in flat, body[-800:]
    else:
        # review 3 (finding 1): the self-test's call is admitted under the workspace's own client and tenant
        assert admitted == [(settings.client_id, 't1')], admitted
        assert '"net":"refused' in flat and '"file":"refused' in flat and '"parent_env":"refused' in flat, body[-800:]


# ---- second step: the confined runners, on the real local images ---------------------------------------------------------
DIGEST = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'   # the task sandbox image the tests run
WRITE_MANIFEST = dict(MANIFEST, name='probe', side_effects=True, egress=['api.shop.example'], secret_refs=['shop_key'])


def _task_sandbox(tmp_path):
    from agentogami.contracts import ExecLimits
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    staging = tmp_path / 'staging'
    staging.mkdir()
    return TaskSandboxHost(image_digest=DIGEST, image='python@' + DIGEST, staging_root=staging,
        limits=ExecLimits(cpus=1.0, memory_bytes=128 * 1024 * 1024, max_processes=24, wall_time_s=30.0, output_bytes=1_048_576),
        scratch_quota_bytes=0, manifest_limit_bytes=65536, sandbox_python='python')


@pytest.fixture(scope='module')
def sidecar():
    """The code-sandbox sidecar a delivered agent gets (deploy/code-sandbox), started with the production flags by the
    launcher, as tests/adapters/test_code_sandbox_docker.py builds and starts it."""
    import asyncio
    import re
    import subprocess
    from pathlib import Path
    from types import SimpleNamespace
    from uuid import uuid4
    from agentogami.adapters.code_sandbox.launcher import DockerSidecars, SidecarLimits
    root = Path(__file__).resolve().parents[2]
    # The Dockerfile starts FROM a runtime image that exists only on the machine that built it (a local image, by digest),
    # and the build runs with no network: without that image there is nothing to test here.
    base = re.search(r'^ARG BASE=(\S+)', (root / 'deploy/code-sandbox/Dockerfile').read_text(encoding='utf-8'), re.M).group(1)
    if subprocess.run(['docker', 'image', 'inspect', base], capture_output=True).returncode != 0:
        pytest.skip("the code sandbox's base image is not on this machine")
    built = subprocess.run(['docker', 'build', '--network', 'none', '-q', '-f', str(root / 'deploy/code-sandbox/Dockerfile'),
                            str(root / 'agentogami/adapters/code_sandbox')], capture_output=True, text=True, timeout=600,
                           env={**os.environ, 'DOCKER_BUILDKIT': '0'})
    assert built.returncode == 0, built.stderr[-500:]
    launcher = DockerSidecars(image=built.stdout.strip().splitlines()[-1],
                              limits=SidecarLimits(cpus=1.0, memory_bytes=256 << 20, max_processes=64, work_bytes=64 << 20),
                              host_id='d633-' + uuid4().hex[:12])
    connector = asyncio.run(launcher.connector(SimpleNamespace(run_id='run-d633', root_run_id='root-d633')))
    yield connector
    asyncio.run(launcher.close())


@pytest.mark.docker
def test_in_a_delivered_agent_a_tool_runs_in_its_code_sandbox_sidecar_and_reaches_nothing_of_the_host(reach, sidecar):
    from agentogami.hosts.custom_tool_sandbox import SidecarToolRunner
    outcome = run_async(CustomTools(runner=SidecarToolRunner(sidecar)).call(
        _declaration(), {'target': reach['target'], 'port': reach['port'], 'gateway_port': reach['gateway_port']}))
    assert outcome.model_result.get('error') is None, outcome.model_result
    _assert_confined(outcome, reach)
    add = custom_tools.declaration_of(dict(MANIFEST, name='add'), 'def add(a: int, b: int) -> dict:\n    return {"sum": a + b}\n',
                                      'sha256:' + 'a' * 64)
    assert run_async(CustomTools(runner=SidecarToolRunner(sidecar)).call(add, {'a': 2, 'b': 3})).model_result == {
        'result': {'sum': 5}}


@pytest.mark.docker
def test_on_the_platform_a_tool_runs_in_the_task_sandbox_and_reaches_nothing_of_the_host(reach, tmp_path):
    from agentogami.hosts.custom_tool_sandbox import TaskSandboxToolRunner
    runner = TaskSandboxToolRunner(_task_sandbox(tmp_path))
    for tools in (CustomTools(runner=runner), CustomTools(runner=runner, fake_writes=True, owner=('c', 't', 'u'))):
        outcome = run_async(tools.call(_declaration(), {'target': reach['target'], 'port': reach['port'], 'gateway_port': reach['gateway_port']}, tenant=('c', 't')))
        assert outcome.model_result.get('error') is None, outcome.model_result
        _assert_confined(outcome, reach)


@pytest.mark.docker
def test_in_the_task_sandbox_a_pure_tool_answers_as_it_did_in_its_tests(tmp_path):
    from agentogami.hosts.custom_tool_sandbox import TaskSandboxToolRunner
    manifest = dict(MANIFEST, name='add')
    code = 'def add(a: int, b: int) -> dict:\n    return {"sum": a + b}\n'
    tools = CustomTools(runner=TaskSandboxToolRunner(_task_sandbox(tmp_path)))
    outcome = run_async(tools.call(custom_tools.declaration_of(manifest, code, 'sha256:' + 'a' * 64), {'a': 2, 'b': 3}, tenant=('c', 't')))
    assert outcome.model_result == {'result': {'sum': 5}}, outcome.model_result


def test_a_tool_that_changes_things_is_refused_by_a_runner_with_no_network_before_any_key_is_read(tmp_path):
    from agentogami.hosts.custom_tool_sandbox import TaskSandboxToolRunner
    from agentogami.hosts.custom_tools import SANDBOX_NO_NETWORK

    class Keys:
        async def current(self, *args):
            raise AssertionError('a key was read for a tool that cannot run')
    code = CODE.replace('def probe(target: str, port: int, gateway_port: int) -> dict:', 'def probe(target: str, port: int, gateway_port: int) -> dict:\n    httpx_post = None')
    declaration = custom_tools.declaration_of(WRITE_MANIFEST, code, 'sha256:' + 'a' * 64,
                                              {'client_id': 'c', 'tenant_id': 't', 'subject_id': 'u'})
    tools = CustomTools(runner=TaskSandboxToolRunner(_task_sandbox(tmp_path)), credentials=object(), authority=Keys())
    outcome = run_async(tools.call(declaration, {'target': 'x', 'port': 1}))
    assert outcome.model_result['error'] == SANDBOX_NO_NETWORK, outcome.model_result



# ---- review 3 (step 2) -----------------------------------------------------------------------------------------------
def test_with_neither_sandbox_there_is_no_runner_and_every_call_is_refused():
    """Mutant A: never a fallback to an unconfined child."""
    from types import SimpleNamespace
    from agentogami.hosts.custom_tool_sandbox import runner_for
    assert runner_for(None, None) is None
    assert runner_for(None, SimpleNamespace(door_connector=None)) is None   # a host that launches sidecars has no door socket


def _fake_host(tmp_path, admission):
    from types import SimpleNamespace
    from agentogami.contracts import ExecLimits
    staging = tmp_path / 'staging'
    staging.mkdir(exist_ok=True)
    return SimpleNamespace(image_digest=DIGEST, options={'admission': admission, 'staging_root': staging,
                           'sandbox_python': 'python', 'approved_images': {DIGEST: 'python@' + DIGEST}},
                           limits=ExecLimits(cpus=1.0, memory_bytes=64 << 20, max_processes=24, wall_time_s=30.0,
                                             output_bytes=1 << 20))


def _fake_docker(monkeypatch, seen, *, hold=0.0):
    import time as clock
    from agentogami.adapters import execution

    def run(argv, limits, **kwargs):
        seen.append(list(argv))
        clock.sleep(hold)
        return 0, b'{"ok": true, "result": {"sum": 5}}\n', b'', False, False
    monkeypatch.setattr(execution, '_execute', run)
    monkeypatch.setattr(execution, '_remove_container', lambda docker, name: None)


ADD = custom_tools.declaration_of(dict(MANIFEST, name='add'), 'def add(a: int, b: int) -> dict:\n    return {"sum": a + b}\n',
                                  'sha256:' + 'a' * 64)


def test_the_task_sandbox_runner_runs_with_no_network_at_all(tmp_path, monkeypatch):
    """Mutant B: this runner's container is started with `--network none`, never a bridge."""
    from agentogami.adapters.sandbox_admission import SandboxAdmission
    from agentogami.hosts.custom_tool_sandbox import TaskSandboxToolRunner
    seen = []
    _fake_docker(monkeypatch, seen)
    tools = CustomTools(runner=TaskSandboxToolRunner(_fake_host(tmp_path, SandboxAdmission())))
    assert run_async(tools.call(ADD, {'a': 2, 'b': 3}, tenant=('c', 't'))).model_result == {'result': {'sum': 5}}
    [argv] = seen
    assert argv[argv.index('--network') + 1] == 'none' and argv.count('--network') == 1, argv


def test_tenants_are_admitted_each_under_their_own_cap(tmp_path, monkeypatch):
    """Finding 1: one tenant's calls are held to its own cap and never block another tenant's."""
    import asyncio
    from agentogami.adapters.sandbox_admission import SandboxAdmission
    from agentogami.hosts.custom_tool_sandbox import TaskSandboxToolRunner
    seen = []
    _fake_docker(monkeypatch, seen, hold=1.0)
    runner = TaskSandboxToolRunner(_fake_host(tmp_path, SandboxAdmission(max_active_runs=8, max_tenant_active_runs=1,
                                                                         max_queued_runs=16)))
    tools = CustomTools(runner=runner, timeout_s=0.5)

    async def three():
        return await asyncio.gather(tools.call(ADD, {'a': 1, 'b': 1}, tenant=('c', 'one')),
                                    tools.call(ADD, {'a': 1, 'b': 1}, tenant=('c', 'one')),
                                    tools.call(ADD, {'a': 1, 'b': 1}, tenant=('c', 'two')))
    first, second, other = run_async(three())
    assert first.model_result == other.model_result == {'result': {'sum': 5}}, (first, other)
    assert second.model_result['error'] == 'tool_unavailable', second.model_result   # held to tenant one's cap of 1


def test_a_call_without_its_tenant_is_refused_by_the_task_sandbox_runner(tmp_path, monkeypatch):
    from agentogami.adapters.sandbox_admission import SandboxAdmission
    from agentogami.hosts.custom_tool_sandbox import TaskSandboxToolRunner
    seen = []
    _fake_docker(monkeypatch, seen)
    outcome = run_async(CustomTools(runner=TaskSandboxToolRunner(_fake_host(tmp_path, SandboxAdmission()))).call(ADD, {'a': 1, 'b': 1}))
    assert outcome.model_result['error'] == 'tool_unavailable' and seen == [], outcome.model_result


def test_the_tool_driver_limits_its_own_cpu_time_and_wall_time_from_the_call_timeout():
    """Finding 5 and 4: the driver sets RLIMIT_CPU and an alarm at the call's timeout before the tool's code runs, so a
    looping tool dies by itself even when its host is gone, and its time counts from when the driver starts."""
    from agentogami.testing.custom_tools_local import LocalProcessRunner
    code = ('import resource, signal\n\n\ndef limits() -> dict:\n'
            '    return {"cpu": list(resource.getrlimit(resource.RLIMIT_CPU)), "alarm": signal.alarm(0)}\n')
    declaration = custom_tools.declaration_of(dict(MANIFEST, name='limits'), code, 'sha256:' + 'a' * 64)
    answer = run_async(CustomTools(runner=LocalProcessRunner(), timeout_s=7.0).call(declaration, {})).model_result['result']
    assert answer['cpu'][0] == 7 and 0 < answer['alarm'] <= 7, answer


@pytest.mark.docker
def test_in_the_task_sandbox_a_looping_tool_stops_at_its_own_timeout(tmp_path):
    """Finding 4: a CPU loop with a 3 s timeout stops near 3 s, not at 3 s plus the container start allowance."""
    import time as clock
    from agentogami.hosts.custom_tool_sandbox import TaskSandboxToolRunner
    loop = custom_tools.declaration_of(dict(MANIFEST, name='spin'), 'def spin() -> dict:\n    while True:\n        pass\n',
                                       'sha256:' + 'a' * 64)
    tools = CustomTools(runner=TaskSandboxToolRunner(_task_sandbox(tmp_path)), timeout_s=3.0)
    started = clock.monotonic()
    outcome = run_async(tools.call(loop, {}, tenant=('c', 't')))
    assert clock.monotonic() - started < 8.0, clock.monotonic() - started
    assert outcome.model_result['error'] == 'tool_timeout', outcome.model_result


@pytest.mark.docker
def test_the_runners_start_up_sweep_removes_only_its_own_expired_containers(tmp_path):
    """Review 3 follow-up: after a host death a call's container is confined but not time-bounded, so the runner, when it is
    built, removes its OWN containers whose call deadline has passed: never a container of another runner or another run
    (`agentogami.execution=1` is shared by every sandbox run on a machine), and never one of its own still within its call."""
    import subprocess
    import time as clock
    from uuid import uuid4
    from agentogami.hosts.custom_tool_sandbox import LABEL, UNTIL, TaskSandboxToolRunner
    runner = TaskSandboxToolRunner(_task_sandbox(tmp_path))
    names = {kind: 'agentogami-sweep-test-' + kind + '-' + uuid4().hex[:8] for kind in ('expired', 'live', 'foreign', 'other')}
    labels = {'expired': [f'{LABEL}={runner.identity}', f'{UNTIL}=1'],
              'live': [f'{LABEL}={runner.identity}', f'{UNTIL}={int(clock.time()) + 3600}'],
              'foreign': ['agentogami.execution=1'],
              'other': [f'{LABEL}=another-runner', f'{UNTIL}=1']}
    try:
        for kind, name in names.items():
            subprocess.run(['docker', 'create', '--name', name, *(arg for label in labels[kind] for arg in ('--label', label)),
                            'python@' + DIGEST, 'true'], check=True, capture_output=True)
        removed = runner.sweep()
        left = set(subprocess.run(['docker', 'ps', '-a', '--format', '{{.Names}}'], capture_output=True, text=True).stdout.split())
        assert names['expired'] not in left and removed == [names['expired']], removed
        assert {names['live'], names['foreign'], names['other']} <= left
    finally:
        subprocess.run(['docker', 'rm', '-f', *names.values()], capture_output=True)


def test_each_call_container_carries_the_runners_label_and_its_deadline(tmp_path, monkeypatch):
    from agentogami.adapters.sandbox_admission import SandboxAdmission
    from agentogami.hosts.custom_tool_sandbox import LABEL, UNTIL, TaskSandboxToolRunner
    seen = []
    _fake_docker(monkeypatch, seen)
    runner = TaskSandboxToolRunner(_fake_host(tmp_path, SandboxAdmission()))
    run_async(CustomTools(runner=runner).call(ADD, {'a': 1, 'b': 1}, tenant=('c', 't')))
    [argv] = seen
    assert f'{LABEL}={runner.identity}' in argv and any(arg.startswith(UNTIL + '=') for arg in argv), argv
    assert argv.index('--entrypoint') > max(i for i, arg in enumerate(argv) if arg.startswith((LABEL, UNTIL))), argv
