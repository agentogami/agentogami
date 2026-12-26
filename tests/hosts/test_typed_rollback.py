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
from decimal import Decimal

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


def _owner_of(api, kernel, wid):
    """(turn, approve): the owner's message to the Brain, and the approval of the build card that waits."""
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
    return turn, approve


async def _two_typed_builds(api, kernel, wid, seen):
    """Design and build v1, then change the design and build v2; the owner approves each build card."""
    turn, approve = _owner_of(api, kernel, wid)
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


async def _review(api, wid):
    found = await api.get(f'/api/workspaces/{wid}/designer/review', headers=_headers())
    assert found.status_code == 200, found.text
    return found.json()


async def _go_live(api, wid, key, spec_hash=None):
    """The one click "Approve and go live" as the page sends it: the approval of the exact version, then the Go live."""
    spec_hash = spec_hash or (await _review(api, wid))['spec']['spec_hash']
    base = f'/api/workspaces/{wid}/designer'
    approved = await api.post(f'{base}/review/approval', headers=_headers(),
        json={'spec_hash': spec_hash, 'decision': 'confirm', 'request_id': f'approve-{key}'})
    if approved.status_code != 200:
        return approved
    return await api.post(f'{base}/deliver', headers=_headers(), json={'spec_hash': spec_hash, 'request_id': f'live-{key}'})


async def _return_to(api, wid, to, key):
    restored = await api.post(f'/api/workspaces/{wid}/spec/rollback', headers=_headers(), json={'to': to, 'request_id': key})
    assert restored.status_code == 200, restored.text
    return restored.json()


def _states(card):
    return {item['phase']: item['status'] for item in card['phases']}


@pytest.mark.parametrize('kept', [True, False], ids=['design-kept-at-its-build', 'built-before-designs-were-kept'])
def test_a_version_returned_to_can_be_put_live_like_a_freshly_built_one(brain_api_db, brain_client, tmp_path, kept):
    """An owner built versions 1 and 2, returned to version 1 and pressed Go live: "This version is not ready to go live yet. The design
    changed after it was built". The saved design was still version 2's. After a return the version's own design is the saved one, so
    nothing waits for a build and Go live is open; also for a version built before the platform kept each build's design. Returning to
    the newest version works the same way, and every version keeps its history."""
    import shutil
    from tests.hosts.test_brain_connection_services import on_the_host
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, _replies)

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            await _two_typed_builds(api, kernel, wid, seen)
            store = products.owned(_who(settings.client_id), wid)
            newest = ops.loads(store.read_file(wid, ops.DRAFT_PATH))
            if not kept:
                shutil.rmtree(products.store()._find(wid) / '.versions' / 'design' / 'agent-draft.json', ignore_errors=True)
            designed_as_built = (await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())).json()['changed_since_build']
            await _return_to(api, wid, 1, 'back-to-1')
            card = await _review(api, wid)
            assert _states(card)['build'] == 'passed', card['phases']
            draft = ops.loads(store.read_file(wid, ops.DRAFT_PATH))
            assert draft.spec['instructions'] == FIRST, "the Brain's next change is made on version 1's design"
            assert Decimal(draft.spec['budget']['per_run']) == Decimal('0.5')
            assert draft.history == newest.history and draft.applied == newest.applied, 'a return deletes no record of a change'
            assert 'weekend' not in ' '.join(entry.value for entry in draft.evidence)
            [current] = (await api.get(f'/api/workspaces/{wid}/next', headers=_headers())).json()['built'],
            assert (current['version'], current['changed']) == (1, False), 'no later change waits for a build'
            board = (await api.get(f'/api/workspaces/{wid}/blueprint', headers=_headers())).json()
            assert (board['changed_since_build'], designed_as_built) == (False, False), 'and the board says so too'
            stale = await _go_live(api, wid, 'stale', seen['second']['spec_ref']['spec_hash'])
            assert stale.status_code == 409, 'the version that was current before the return cannot be put live by an old page'
            pressed = await _go_live(api, wid, 'one')
            assert pressed.status_code == 200 and pressed.json()['deliver']['clicked'], pressed.text
            await _return_to(api, wid, 2, 'back-to-2')
            again = ops.loads(store.read_file(wid, ops.DRAFT_PATH))
            assert again == newest, 'the newest version comes back exactly as it was designed'
            assert _states(await _review(api, wid))['build'] == 'passed'
            assert (await _go_live(api, wid, 'two')).status_code == 200
    on_the_host(brain_client, scenario())


def test_a_return_cut_off_between_the_design_and_the_agent_is_finished_by_the_same_request(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The saved design goes back before the agent does. A crash between the two leaves the request open; its retry finishes both, and
    the design that was put aside is still there for the way back. A refused return changes neither."""
    from tests.hosts.test_brain_connection_services import on_the_host
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, _replies)

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            await _two_typed_builds(api, kernel, wid, seen)
            store = products.owned(_who(settings.client_id), wid)
            newest = ops.loads(store.read_file(wid, ops.DRAFT_PATH))
            refused = await api.post(f'/api/workspaces/{wid}/spec/rollback', headers=_headers(), json={'to': 9, 'request_id': 'no-such'})
            assert refused.status_code == 400 and ops.loads(store.read_file(wid, ops.DRAFT_PATH)) == newest
            commit = type(store).commit_agent_binding

            def cut(*args, **kwargs):
                raise OSError('the process ended here')
            monkeypatch.setattr(type(store), 'commit_agent_binding', cut)
            lost = await api.post(f'/api/workspaces/{wid}/spec/rollback', headers=_headers(), json={'to': 1, 'request_id': 'cut-off'})
            assert lost.status_code == 503 and store.status(wid)['spec_current'] == 2, lost.text
            monkeypatch.setattr(type(store), 'commit_agent_binding', commit)
            await _return_to(api, wid, 1, 'cut-off')
            assert store.status(wid)['spec_current'] == 1
            assert ops.loads(store.read_file(wid, ops.DRAFT_PATH)).spec['instructions'] == FIRST
            assert _states(await _review(api, wid))['build'] == 'passed'
            await _return_to(api, wid, 2, 'and-back')
            assert ops.loads(store.read_file(wid, ops.DRAFT_PATH)) == newest
    on_the_host(brain_client, scenario())


def test_a_version_returned_to_shows_as_live_starting_or_stopped_and_start_again_starts_it(brain_api_db, brain_client, tmp_path, monkeypatch):
    """What an owner saw after going back to a version that had been live: "Ready to go live" and the button "Approve and go live" beside a
    version the server was already serving; and after a Stop "Built, ready to go live", with no Start again. The person put that version
    live before, so a return to it is the same agent: live, being started, or stopped, and Start again starts it. A version that was
    never live still waits for its own Go live, and each return has its one line in the conversation."""
    from agentogami.hosts.golive import GOLIVE_VAR, GoLive
    from tests.hosts.test_brain_connection_services import on_the_host
    from tests.hosts.test_golive import Exporter, serve_with_deployer
    monkeypatch.setenv(GOLIVE_VAR, str(tmp_path / 'spool'))
    packages = Exporter()
    monkeypatch.setattr(GoLive, 'exporter', property(lambda self: packages))
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, _replies)

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            base = f'/api/workspaces/{wid}'

            async def standing():
                found = await api.get(f'{base}/next', headers=_headers())
                assert found.status_code == 200, found.text
                return found.json()

            async def served():
                serve_with_deployer(tmp_path, provider_label='gateway')
                return await standing()

            def says(found):
                built, live = found['built'], found['live']
                return (built['version'], built['clicked'], built['can_go_live'], built['changed'], live['status'], live['current'])
            await _two_typed_builds(api, kernel, wid, seen)
            assert (await _go_live(api, wid, 'two')).status_code == 200
            assert says(await served()) == (2, True, False, False, 'live', True)

            await _return_to(api, wid, 1, 'back-to-1')          # version 1 was never live: version 2 keeps serving until its own Go live
            found = await standing()
            assert says(found) == (1, False, True, False, 'live', False), 'approved with its build, and it waits for its Go live'
            assert found['open_cards'] == ['version']
            assert (await _go_live(api, wid, 'one')).status_code == 200
            assert says(await served()) == (1, True, False, False, 'live', True)

            await _return_to(api, wid, 2, 'back-to-2')          # version 2 was live before: the server puts it live by itself
            found = await standing()
            assert says(found) == (2, True, False, False, 'waiting' if found['live']['status'] == 'waiting' else 'starting', True), found
            assert found['open_cards'] == [], 'no "Approve and go live" for a version that is being put live'
            found = await served()
            assert says(found) == (2, True, False, False, 'live', True) and found['open_cards'] == []
            assert _states(await _review(api, wid))['deliver'] == 'passed'

            stopped = await api.post(f'{base}/designer/live/stop', headers=_headers(), json={'request_id': 'stop-1'})
            assert stopped.status_code == 200, stopped.text
            found = await served()
            assert says(found) == (2, True, False, False, 'stopped', True) and found['live']['can_start'], found
            async def stopped_at():
                return (await api.get(f'{base}/designer/live', headers=_headers())).json()['stopped_at']
            stop = products.owned(_who(settings.client_id), wid)._events(wid)[-1]
            assert await stopped_at() == stop['at'], stop

            await _return_to(api, wid, 1, 'back-to-1-again')    # stopped: going back starts nothing, Start again starts version 1
            found = await served()
            assert says(found) == (1, True, False, False, 'stopped', True) and found['live']['can_start'], found
            assert found['open_cards'] == []
            card = await _review(api, wid)
            assert [item['reasons'] for item in card['phases'] if item['phase'] == 'deliver'] == [
                ['You stopped the agent; it is built and can be started again']]
            other = {**_headers(), 'Authorization': 'Bearer someone-else'}
            assert (await api.post(f'{base}/designer/live/start', headers=other, json={'request_id': 'attack'})).status_code in (401, 403, 404)
            started = await api.post(f'{base}/designer/live/start', headers=_headers(), json={'request_id': 'start-1'})
            assert started.status_code == 200, started.text
            assert await stopped_at() is None
            found = await served()
            assert says(found) == (1, True, False, False, 'live', True), 'Start again starts the version returned to'
            from agentogami.contracts import SpecRef
            assert packages.expected[-1] == SpecRef.model_validate(products.store().status(wid)['spec_ref'])

            thread = await api.get(f'{base}/brain/transcript', headers=_headers())
            lines = [(item['record'], item['version']) for item in _record_items(thread.json())]
            assert [item.get('live', False) for item in _record_items(thread.json()) if item['record'] == 'restore'] == [False, True, False], (
                'only the return that itself put a version live says so')
            assert [line for line in lines if line[0] == 'restore'] == [('restore', 1), ('restore', 2), ('restore', 1)], lines
    on_the_host(brain_client, scenario())


@pytest.mark.parametrize('kept', [True, False], ids=['design-kept-at-its-build', 'built-before-designs-were-kept'])
def test_the_next_change_after_a_return_is_made_on_the_version_returned_to(brain_api_db, brain_client, tmp_path, kept):
    """After going back to version 1 the owner asks for a change. The next version is version 1 with that change, never version 2's text,
    and it keeps what was set for version 1 (its spend per answer)."""
    import shutil
    from tests.hosts.test_brain_connection_services import on_the_host

    def replies(build):
        return [*_replies(build)[:-1], ToolCall('propose_agent_ops', {'ops': [
            {'op': 'edit_purpose', 'old': 'from the cafe guide', 'new': 'from the cafe guide, in one sentence', 'evidence': say(),
             'why': 'The owner wants short answers.'}]}), Text('Drafted a third time.'), build, Text('Build 3 complete')]
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, replies)

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            await _two_typed_builds(api, kernel, wid, seen)
            if not kept:
                shutil.rmtree(products.store()._find(wid) / '.versions' / 'design' / 'agent-draft.json')
            await _return_to(api, wid, 1, 'back-to-1')
            turn, approve = _owner_of(api, kernel, wid)
            await turn('typed-design-3', 'Please answer in one sentence.')
            assert (await api.get(f'/api/workspaces/{wid}/next', headers=_headers())).json()['built']['changed'], 'now a change does wait'
            await turn('typed-build-3', 'Build it')
            await approve()
            status = products.store().status(wid)
            assert status['spec_current'] == 3
            from agentogami.contracts import SpecRef
            built = await kernel.composer._snapshot(SpecRef.model_validate(status['spec_ref']))
            assert built.instructions == 'You answer the cafe questions from the cafe guide, in one sentence.'
            assert built.budget.per_run == Decimal('0.5')
            assert _states(await _review(api, wid))['build'] == 'passed'
    on_the_host(brain_client, scenario())


def _record_items(value):
    """Every record line of a transcript answer, in order."""
    if isinstance(value, dict):
        if value.get('kind') == 'record':
            return [value]
        return [item for part in value.values() for item in _record_items(part)]
    return [item for part in value for item in _record_items(part)] if isinstance(value, list) else []
