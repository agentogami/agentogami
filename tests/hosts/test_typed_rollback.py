"""N1 (lane-B rerun): rollback to V1 was refused for an agent built from the designer's typed draft.

Build a FAQ agent (v1), change the design and build v2, return to v1 on the Versions tab, confirm: POST
/api/workspaces/{ws}/spec/rollback answered 400 "The saved version cannot be restored with current provenance, tools, or
policy." The restore recompiled the version's frozen BuildSpec-shaped snapshot and compared it with the committed AgentSpec;
a typed build's snapshot is a stand-in (its purpose and spend), so it never recompiles to the typed agent (its spend guardrail
`budget.per_deployment_day` is not in the snapshot) and the comparison could not hold.

A typed version is restored from its own frozen, hash-verified AgentSpec, redeployed under ASSIST (under its own profile where the
deployment's approval rules cannot compose ASSIST, as on the packaged brain), after the safety checks that mean something for it: the snapshot is the stand-in of that very spec, the spec reproduces itself, its kept queries and
credentials are unchanged. A refusal names its reason.
"""
import json

import httpx
import pytest
import yaml
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from brain import designer_ops as ops
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.hosts.test_brain_designer_tools_native import WORDS, say, with_designer_tool

pytestmark = pytest.mark.postgres
FIRST = 'You answer the cafe questions from the cafe guide.'
SECOND = 'You answer the cafe questions and mention the weekend hours.'


def _design(text, spend, why=None, base=None):
    # 05.60: once the agent is built (the second design), a prompt, guardrail or dial change carries its why; P97a: and a
    # whole replacement of the instructions names the instructions it replaces
    extra = {} if why is None else {'why': why}
    return [{'op': 'set_purpose', 'text': text, 'evidence': say(), **extra, **({} if base is None else {'base': base})},
            {'op': 'set_guardrail', 'setting': 'budget_per_run', 'value': spend, 'evidence': say('Help café staff'), **extra},
            {'op': 'set_guardrail', 'setting': 'budget_per_day', 'value': 5, 'evidence': say('Help café staff'), **extra}]


async def _two_typed_builds(api, kernel, wid, seen):
    """Design and build v1, then change the design and build v2; the owner approves each build card."""
    async def turn(key, text):
        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': text, 'request_key': key})
        assert started.status_code == 202, started.text
        [lease] = await kernel.runtime._claim_for_worker('typed-rollback', 1)
        await kernel.runtime.execute(lease)
    async def approve():
        [approval] = (await api.get('/api/approvals', headers=_headers())).json()
        decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
            json={'decision': 'approve', 'revision': approval['revision']})
        assert decided.status_code == 200, decided.text
        [lease] = await kernel.runtime._claim_for_worker('typed-rollback', 1)
        await kernel.runtime.execute(lease)
    await turn('typed-design-1', f'{WORDS}. Please design it.')
    chosen = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
        json={'profile': 'act', 'expected_revision': 0})
    assert chosen.status_code == 200, chosen.text
    await turn('typed-build-1', 'Build it')
    await approve()
    seen['first'] = (await api.get(f'/api/workspaces/{wid}/status', headers=_headers())).json()
    await turn('typed-design-2', 'Please also mention the weekend hours, and build it again.')
    await turn('typed-build-2', 'Build it')
    await approve()
    seen['second'] = (await api.get(f'/api/workspaces/{wid}/status', headers=_headers())).json()


def _rig(brain_api_db, brain_client, tmp_path, replies):
    with_designer_tool(brain_client)
    deploy_path = brain_client / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'typed-rollback-workspaces')
    wid = products.create(_who(settings.client_id))
    seen = {}

    def build_request(_):
        async def call(__):
            draft = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
            return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})
        return call
    model = CensusTransport('anthropic', replies(build_request(None)))
    return settings, client, products, wid, seen, model


def _serving(settings, client, products, model):
    import contextlib

    @contextlib.asynccontextmanager
    async def serve():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    yield api, kernel
    return serve()


def _replies(build):
    return [ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_agent_ops', {'ops': _design(FIRST, 0.5)}), Text('Drafted.'), build, Text('Build 1 complete'),
        ToolCall('propose_agent_ops', {'ops': _design(SECOND, 0.6, 'The owner wants the weekend hours mentioned.', base=ops.purpose_hash(FIRST))}), Text('Drafted again.'), build, Text('Build 2 complete'),
        Text('Restored answer')]


@pytest.mark.parametrize('assist_refused', [False, True], ids=['assist-composes', 'only-approval-under-assist-refuses'])
def test_a_typed_version_is_restored_on_the_packaged_brain_and_answers_as_it_did(
        brain_api_db, brain_client, tmp_path, monkeypatch, assist_refused):
    """Lane-B rerun, N1: build v1, build v2, return to v1 on the Versions tab, confirm: v1 is live. ASSIST is tried
    first. The packaged brain's policy asks approvals for its own tools; since D5 (e2e golden bakery) that is no reason to
    refuse ASSIST for a design whose tools are all reads, so this read-only version (built as ACT by its owner's choice)
    comes back as ASSIST. (1), the other case: where ASSIST is refused and ONLY by approval-under-assist (an agent with
    a connector or a writing capability), the version comes back under the profile it was built and approved under, with its
    exact policy, approvals in force. That refusal is forced here (the fixture design has no such part).""",
    from tests.hosts.test_brain_connection_services import on_the_host
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, _replies)

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            await _two_typed_builds(api, kernel, wid, seen)
            assert seen['first']['spec_current'] == 1 and seen['second']['spec_current'] == 2
            assert seen['first']['spec_ref'] != seen['second']['spec_ref']
            if assist_refused:
                from types import SimpleNamespace
                real = kernel._spec_routes.composer.validate

                def validate(spec):
                    if spec.profile.value == 'assist':
                        return SimpleNamespace(ok=False, refusals=[SimpleNamespace(rule='approval-under-assist')])
                    return real(spec)
                monkeypatch.setattr(kernel._spec_routes.composer, 'validate', validate)
            restored = await api.post(f'/api/workspaces/{wid}/spec/rollback', headers=_headers(),
                json={'to': 1, 'request_id': 'typed-restore'})
            assert restored.status_code == 200, restored.text
            result = restored.json()
            status = products.store().status(wid)
            assert status['spec_current'] == result['current'] == result['rolled_back_to'] == 1
            assert result['restored'] == ['spec'] and result['profile'] == ('act' if assist_refused else 'assist')
            from agentogami.contracts import SpecRef
            live = await kernel.composer._snapshot(SpecRef.model_validate(status['spec_ref']))
            first = await kernel.composer._snapshot(SpecRef.model_validate(seen['first']['spec_ref']))
            # v1 is live again: its own instructions and spend guardrails, its profile, the deployment's approval rules in force
            assert live.instructions == first.instructions == FIRST
            from agentogami.contracts import Profile
            assert live.profile == (first.profile if assist_refused else Profile.ASSIST) and first.profile is Profile.ACT
            assert live.budget == first.budget and live.budget.per_deployment_day is not None, 'the typed guardrail'
            assert live.policy == kernel.client.spec.policy and live.policy.approvals
            assert status['spec_ref'] != seen['first']['spec_ref'] != seen['second']['spec_ref'], 'a new request-specific agent'
            designed = await api.post(f'/api/workspaces/{wid}/agent/runs', headers=_headers(),
                json={'input': 'Answer me', 'request_key': 'restored-run'})
            assert designed.status_code == 202, designed.text
            [lease] = await kernel.runtime._claim_for_worker('restored-agent', 1)
            await kernel.runtime.execute(lease)
            assert FIRST.encode() in model.requests[-1].body and SECOND.encode() not in model.requests[-1].body
            replay = await api.post(f'/api/workspaces/{wid}/spec/rollback', headers=_headers(),
                json={'to': 1, 'request_id': 'typed-restore'})
            assert replay.status_code == 200 and replay.json() == result
    on_the_host(brain_client, scenario())


def test_a_typed_version_whose_saved_record_no_longer_matches_its_spec_is_refused_by_name(
        brain_api_db, brain_client, tmp_path):
    """The safety check that means something for a typed version: its frozen version record is the stand-in of the very spec that
    was built. A record changed after the build is refused, under its own reason, before anything is prepared."""
    from tests.hosts.test_brain_connection_services import on_the_host
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, _replies)

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            await _two_typed_builds(api, kernel, wid, seen)
            path = products.store()._find(wid) / 'design' / 'spec' / 'v1.json'
            frozen = json.loads(path.read_text(encoding='utf-8'))
            frozen['system_prompt'] = 'A different agent altogether.'
            path.write_text(json.dumps(frozen), encoding='utf-8')
            before = products.store().status(wid)
            refused = await api.post(f'/api/workspaces/{wid}/spec/rollback', headers=_headers(),
                json={'to': 1, 'request_id': 'typed-restore'})
            assert refused.status_code == 400, refused.text
            assert refused.headers['x-refusal-reason'] == 'snapshot_differs'
            assert 'differs from the agent that was built' in refused.json()['detail']
            assert products.store().status(wid) == before and products.store().recall_result(wid, 'typed-restore') is None
    on_the_host(brain_client, scenario())
