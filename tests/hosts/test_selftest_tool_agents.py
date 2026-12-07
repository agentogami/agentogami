"""A self-test case of an agent with the code sandbox runs to a graded result, on a host configured as the home stacks are: the
brain's host has the task sandbox and starts code-sandbox sidecars itself (`AGENTOGAMI_TASK_SANDBOX_CONFIG`, a `DockerSidecars`
launcher), and the case's target kernel gets a fresh set of sidecars (quality_starter, S1 / ).

Self-test bug 2026-12-02: every case of a code-sandbox agent (Stack 1) and a custom-tool agent (Stack 2) ended invalid with a
ValueError, which looked tied to the tools. It was the test world those agents' self-tests named (tests/hosts/test_world_rows_unfit_pg.py);
this test pins that the tool itself takes a self-test case to its grade (the custom-tool one is
tests/hosts/test_custom_tool_write_selftest.py). No sidecar starts: the case's answer calls no tool."""
import json

import pytest

from clients.brain.test_asgi_brain import _headers, brain_client  # noqa: F401  (fixture)
from test_api import no_network  # noqa: F401
from test_quality_driver import _case, brain_api_db  # noqa: F401  (fixture)
import test_http_recipe_selftest as recipe_selftest
import test_selftest_approved_writes as writes
from agentogami.testing.census.models import Text

pytestmark = pytest.mark.postgres
QUESTION = 'What is 6 times 7?'
ANSWER = '42'


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


def _launcher():
    from agentogami.adapters.code_sandbox.launcher import DockerSidecars, SidecarLimits
    from agentogami.hosts.code_sandbox import CodeSandboxHost
    limits = SidecarLimits(cpus=1.0, memory_bytes=256 << 20, max_processes=64, work_bytes=64 << 20)
    return CodeSandboxHost(launcher=DockerSidecars(image='sandbox@sha256:' + 'c' * 64, limits=limits, host_id='h'))


def _operator(products, settings, wid, name, config):
    """The draft as the designer leaves it for the code sandbox: the operator profile, internal, with the capability."""
    from brain import designer_ops as ops
    from agentogami.contracts import AgentSpec
    from agentogami.kernel.compose.load import spec_hash
    draft = ops.loads(products.store().read_file(wid, ops.DRAFT_PATH))
    spec = {**draft.spec, 'profile': 'operator', 'audience': 'internal',
            'capabilities': {**draft.spec.get('capabilities', {}), name: config}}
    digest = spec_hash(AgentSpec.model_validate(spec))
    products.store().write_file(wid, ops.DRAFT_PATH, ops.dumps(draft.model_copy(update={'spec': spec, 'spec_hash': digest})),
                                authority='brain')
    return digest


async def _answer(sent_request):
    return Text(ANSWER)


def test_a_self_test_case_of_a_code_sandbox_agent_runs_to_its_grade(brain_api_db, brain_client, tmp_path, monkeypatch):
    staging = tmp_path / 'staging'
    staging.mkdir()
    config = tmp_path / 'task-sandbox.json'
    config.write_text(json.dumps({'image_digest': 'sha256:' + 'e' * 64, 'image': 'python@sha256:' + 'e' * 64,
        'staging_root': str(staging), 'limits': {'cpus': 1.0, 'memory_bytes': 268435456, 'max_processes': 64,
        'wall_time_s': 60.0, 'output_bytes': 65536}, 'scratch_quota_bytes': 10485760, 'manifest_limit_bytes': 65536,
        'sandbox_python': 'python'}))
    monkeypatch.setenv('AGENTOGAMI_TASK_SANDBOX_CONFIG', str(config))
    opened = recipe_selftest.open_kernel
    monkeypatch.setattr(recipe_selftest, 'open_kernel', lambda *a, **k: opened(*a, **{'_code_sandbox': _launcher(), **k}))
    monkeypatch.setattr(writes, '_with_capability', _operator)
    published = writes._published

    async def chosen_internal(api, kernel, wid, **kwargs):
        # the client's own choice of the internal audience the code sandbox needs, before the build card
        response = await api.put(f'/api/workspaces/{wid}/composition/audience', headers=_headers(),
                                 json={'audience': 'internal', 'expected_revision': 0})
        assert response.status_code == 200, response.text
        return await published(api, kernel, wid, **kwargs)
    monkeypatch.setattr(writes, '_published', chosen_internal)
    case = _case('sum', {'answer': ANSWER}, kind='question', text=QUESTION)
    seen = writes._run_selftest(brain_api_db, brain_client, tmp_path, monkeypatch, capability='code_sandbox', config={},
                                case=case, answer=_answer, scopes=('tools.execute',))
    assert seen['row']['result'] == 'passed', (seen['row'], seen['report'])
    assert seen['report'].phase == 'completed', seen['report']
