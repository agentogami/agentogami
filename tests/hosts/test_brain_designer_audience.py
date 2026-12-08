"""The person's audience choice reaches the build, the replay and the rollback exactly.

The audience is never a BuildSpec key or a draft field. A build is customer unless its owner chose internal; the approved
manifest names the choice; a replay of an approved build keeps what it built; a rollback restores the audience the old version
was compiled with, not the one chosen since."""
import json

import pytest
from test_api import ALICE, api_db, no_network, on_the_host, serving  # noqa: F401
from test_brain_designer_rollback import workspace
from test_product_rollback import restore_client
from wiring_harness import settings_for

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from brain import designer_ops as ops
from brain.ext.workspace import WorkspaceError
from agentogami.hosts.rollback_service import _metadata

pytestmark = pytest.mark.postgres

OWNER = {'client_id': 'assist-minimal', 'tenant_id': 'tenant', 'subject_id': 'owner'}


def choose(store, wid, audience):
    status = store.status(wid)
    store.set_build_audience(wid, expected_revision=store.build_audience(wid)['revision'], audience=audience,
                             principal=status['principal'])


def prov(store, wid):
    root = store._find(wid) / 'design' / 'spec-provenance'
    return {path.name: json.loads(path.read_text(encoding='utf-8')) for path in root.glob('k-*.json')}


def built(store, wid):
    """Every committed build manifest of the workspace by the instructions it built, with the spec it registered."""
    root = store._find(wid) / 'design' / 'spec-provenance'
    manifests = [json.loads(path.read_text(encoding='utf-8')) for path in root.glob('k-*.json')]
    return {item['spec']['instructions']: item for item in manifests}


def test_a_build_is_customer_unless_its_owner_chose_internal_and_a_replay_keeps_it(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('aud-build')
    root = restore_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid, store, buildspec, typed = await workspace(api, root)
            await buildspec('A CUSTOMER BUILD', 'aud-customer')
            choose(store, wid, 'internal')
            first = await buildspec('AN INTERNAL BUILD', 'aud-internal')
            made = built(store, wid)
            customer, internal = made['A CUSTOMER BUILD'], made['AN INTERNAL BUILD']
            assert customer['spec'].get('audience', 'customer') == 'customer' and customer['metadata']['audience'] == 'customer'
            assert internal['spec']['audience'] == 'internal' and internal['metadata']['audience'] == 'internal'
            # review HIGH-1: these builds carry no verified owner card (a fixture approval id), so the customer build
            # recorded no choice (live P7 records only the owner's own card); the client's internal choice is revision 1
            assert internal['build_audience']['audience'] == 'internal' and internal['build_audience']['revision'] == 1
            # the owner changes their mind; the same approved build replayed is the build already made
            choose(store, wid, 'customer')
            again = await buildspec('AN INTERNAL BUILD', 'aud-internal')
            assert again == first
            assert built(store, wid) == made
    on_the_host(root, scenario())


def test_a_typed_draft_never_sets_its_audience_the_owners_choice_does(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('aud-typed')
    root = restore_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid, store, buildspec, typed = await workspace(api, root)
            # a draft that asks for internal still builds as the owner's (default) customer
            await typed('TYPED, CUSTOMER', 'typed-customer', extra={'audience': 'internal'})
            first = built(store, wid)['TYPED, CUSTOMER']
            assert first['spec'].get('audience', 'customer') == 'customer' and first['metadata']['audience'] == 'customer'
            choose(store, wid, 'internal')
            await typed('TYPED, INTERNAL', 'typed-internal')
            second = built(store, wid)['TYPED, INTERNAL']
            assert second['typed'] is True and second['spec']['audience'] == 'internal'
            assert second['metadata']['audience'] == 'internal' and second['build_audience']['audience'] == 'internal'
    on_the_host(root, scenario())


async def rollback_to(api, wid, version, key):
    return await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                                 json={'to': version, 'request_id': key})


@pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio on a client that is not the brain
def test_a_rollback_restores_the_audience_the_old_version_was_built_with(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('aud-rollback')
    root = restore_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid, store, buildspec, typed = await workspace(api, root)
            await buildspec('VERSION ONE FOR CUSTOMERS', 'rb-one')            # customer
            choose(store, wid, 'internal')
            await buildspec('VERSION TWO FOR THE TEAM', 'rb-two')             # internal
            seen = set(prov(store, wid))
            restored = await rollback_to(api, wid, 1, 'to-customer')
            assert restored.status_code == 200, restored.text
            assert store.build_audience(wid)['audience'] == 'internal', "the owner's current choice is not rewritten"
            [name] = set(prov(store, wid)) - seen
            one = prov(store, wid)[name]
            assert one['spec'].get('audience', 'customer') == 'customer' and one['metadata']['audience'] == 'customer'
            # and the other way round: the owner is now customer, version two was built for the team
            choose(store, wid, 'customer')
            seen = set(prov(store, wid))
            assert (await rollback_to(api, wid, 2, 'to-internal')).status_code == 200
            [name] = set(prov(store, wid)) - seen
            two = prov(store, wid)[name]
            assert two['spec']['audience'] == 'internal' and two['metadata']['audience'] == 'internal'
            assert store.build_audience(wid)['audience'] == 'customer'
    on_the_host(root, scenario())


def test_a_historical_record_without_an_audience_restores_as_the_customer_build_it_was():
    record = {'name': 'w', 'version': 'v', 'model': 'm', 'max_output_tokens': 100, 'profile': 'assist', 'tool_modules': [],
              'mcp_tools': {}, 'capability_configs': {}, 'skill_pins': []}
    assert _metadata(record).audience == 'customer'
    assert _metadata({**record, 'audience': 'internal'}).audience == 'internal'
    for broken in ({**record, 'audience': 'public'}, {**record, 'audience': None}, {**record, 'extra': 1}):
        with pytest.raises(WorkspaceError, match='incomplete'):
            _metadata(broken)


def test_a_build_approved_for_one_audience_cannot_commit_another(brain_api_db, brain_client, tmp_path):
    """The approval names the audience; choosing again before the build runs refuses it and builds nothing."""
    from types import SimpleNamespace

    import httpx
    from clients.brain.test_asgi_brain import _secrets, _who
    from tests.hosts.test_brain_connection_services import on_the_host as on_brain_host

    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'aud-stale-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    store = products.owned(actor, wid)
    store.set_build_profile(wid, expected_revision=0, profile='act', principal={
        'client_id': actor.client_id, 'tenant_id': actor.tenant_id, 'subject_id': actor.subject_id})
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'APPROVED'})
    store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    from hashlib import sha256
    approved = 'sha256:' + sha256(content.encode()).hexdigest()

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                destination = _KernelBuildDestination(products, kernel._spec_routes, actor, wid, client=client)
                shown = destination.preconditions(wid)          # what the approval card was shown
                action = SimpleNamespace(idempotency_key='k1', approval_id='a1', grant_id=None, prepared=SimpleNamespace(
                    tool='brain.build_agent', tool_version='1', resource_key=f'brain:workspace:{wid}',
                    args={'workspace_id': wid, 'spec_hash': approved},
                    model_dump=lambda mode='json': {'preconditions': shown}))
                receipt, captured = destination._capture(action)
                assert receipt is None and captured[0]['build_audience']['audience'] == 'customer'
                described = json.loads(destination.describe(SimpleNamespace(workspace_id=wid, spec_hash=approved),
                                                            shown))
                assert described['build_audience']['audience'] == 'customer' and described['metadata']['audience'] == 'customer'
                choose(store, wid, 'internal')
                with pytest.raises(WorkspaceError, match='audience changed'):
                    destination._capture(action)
    on_brain_host(brain_client, scenario())
