"""After a return, every page and the Brain say the same of the version the owner returned to.

The header said "9 of 10 tests passed" for it, while the Tests page said that this version was never tested and that its results are of an
earlier version, the Build record counted its confirmed purpose as open, and the Brain was told that the owner had yet to approve it. A
return commits the version under a reference of its own, and those reads asked only for that one. The owner's approval of its own build
stands for it too, and only theirs: a refusal said since then, another design or another person's build counts for nothing.

No live model: the Brain and the agent under test are scripted. Postgres tests need the test database.
"""
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_autopilot_window import _no_deployment_judge  # noqa: F401
from test_brain_mounting_union import _serve
from test_improve_after_build import _built
from test_promised_self_test import _changed, _publish
from test_returned_version_self_test import _quality, _tested
from test_self_test_after_a_rebuild import _agent, _rebuild
from tests.capabilities.test_quality_sets import CASE
from tests.hosts.test_brain_connection_services import on_the_host
from tests.hosts.test_brain_designer_tools_native import WORDS
from tests.hosts.test_typed_rollback import _go_live, _replies, _return_to, _rig, _serving, _states, _two_typed_builds
from agentogami.capabilities.quality.triggers import STALE, UNTESTED
from agentogami.contracts import SpecRef
from agentogami.hosts.spec_approval import record_spec_decision
from agentogami.testing.census.models import Text
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
PAGES = ('blueprint', 'designer/review')
OPEN = 'exact specification not yet approved by the client'
CLICK = "only the client's Go live click puts it live"


async def _read(api, wid, path):
    found = await api.get(f'/api/workspaces/{wid}/{path}', headers=_headers())
    assert found.status_code == 200, found.text
    return found.json()


async def _after_a_return(api, kernel, products, wid):
    """Version 1 is built and tested, version 2 is built, and the owner returns to version 1. Returns (its test, what the pages said of it
    before)."""
    await _built(api, kernel, wid)
    await _publish(api, kernel, wid)
    first = await _tested(api, kernel, products, wid, 'first-version')
    before = {path: await _read(api, wid, path) for path in ('improvement',)}
    await _rebuild(api, kernel, wid, 'Say more, please.')
    assert (await _read(api, wid, 'improvement'))['improve']['reason'] == UNTESTED, 'version 2 was not tested'
    await _return_to(api, wid, 1, 'back-to-1')
    return first, before


async def _the_tests_page(api, products, wid, first, before):
    now = products.store().status(wid)['spec_ref']
    report = (await _quality(api, wid))['report']
    assert (report['evaluation_id'], report['current']['number']) == (first.evaluation_id, 1)
    assert report['current']['version'] == now['version'] != first.claim.request.agent_version.version, 'the page compares it with the current build'


async def _its_improve_panel(api, products, wid, first, before):
    state = await _read(api, wid, 'improvement')
    assert state['improve'] == before['improvement']['improve'] and state['improve']['reason'] not in (UNTESTED, STALE)
    assert state['baseline_evaluation_id'] == before['improvement']['baseline_evaluation_id'] == first.evaluation_id


@pytest.mark.parametrize('page', [_the_tests_page, _its_improve_panel])
def test_the_tests_page_knows_the_last_test_of_a_version_returned_to(brain_api_db, brain_client, tmp_path, page):
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE], _changed, Text('Built again.'))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await page(api, products, wid, *await _after_a_return(api, kernel, products, wid))
    run_async(scenario())


async def _before_and_after(api, kernel, wid):
    """Two versions built on the owner's cards, and a return to version 1. Yields what the pages read of it before and after."""
    from tests.hosts.test_typed_rollback import _owner_of
    turn, approve = _owner_of(api, kernel, wid)
    await turn('typed-design-1', f'{WORDS}. Please design it.')
    await turn('typed-build-1', 'Build it')
    await approve()
    before = {path: await _read(api, wid, path) for path in PAGES}
    await turn('typed-design-2', 'Please also mention the weekend hours, and build it again.')
    await turn('typed-build-2', 'Build it')
    await approve()
    await _return_to(api, wid, 1, 'back-to-1')
    return before, turn


def test_a_version_returned_to_keeps_its_builds_approval_on_every_page_and_in_what_the_brain_is_told(brain_api_db, brain_client, tmp_path):
    """Going live stays the owner's own click."""
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, _replies)

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            before, turn = await _before_and_after(api, kernel, wid)
            assert before['designer/review']['approval']['approved'] is True
            wrong = []
            # the Build record
            was, now = (({tile['key']: tile['state'] for tile in page['tiles']}, page['ready_count'])
                        for page in (before['blueprint'], await _read(api, wid, 'blueprint')))
            assert was[0]['purpose'] == 'verified'
            wrong += [('the Build record', was, now)] * (was != now)
            # the review card
            card = await _read(api, wid, 'designer/review')
            was, now = (({key: page['approval'][key] for key in ('approved', 'rejected')}, page['deliver'], _states(page))
                        for page in (before['designer/review'], card))
            assert was[1]['clicked'] is False and was[1]['available'] is True
            wrong += [('the review card', was, now)] * (was != now)
            # what the platform tells the Brain
            await turn('is-it-ready', 'Is it ready?')
            told = model.requests[-1].body.decode()
            wrong += [('the Brain', OPEN)] * (OPEN in told)
            assert wrong == []
            assert CLICK in told, 'what is open is said'
    on_the_host(brain_client, scenario())


@pytest.mark.parametrize('attack', ['refused_since', 'another_design', 'another_owner'])
def test_attack_only_the_owners_standing_approval_of_that_very_version_counts(brain_api_db, brain_client, tmp_path, attack):
    from agentogami.hosts.spec_approval import version_approval
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, _replies)
    who = _who(settings.client_id)

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            await _before_and_after(api, kernel, wid)
            store = products.store()
            ref = SpecRef.model_validate(store.status(wid)['spec_ref'])
            assert version_approval(store, wid, who, ref).approved
            if attack == 'another_owner':
                assert not version_approval(store, wid, who.model_copy(update={'subject_id': 'somebody-else'}), ref).approved
                return
            if attack == 'refused_since':
                record_spec_decision(store, wid, who, ref, decision='reject', request_id='no')
            else:
                with store.writer(wid):
                    status = store.status(wid)
                    status['build_keys'] = {key: row if key.startswith('restore:') else {**row, 'spec_hash': 'sha256:' + '0' * 64}
                                            for key, row in status['build_keys'].items()}
                    store._write_status(wid, status)
            card = await _read(api, wid, 'designer/review')
            assert card['approval']['approved'] is False and card['approval']['rejected'] is (attack == 'refused_since')
            assert card['deliver']['available'] is False
    on_the_host(brain_client, scenario())


def test_the_build_record_says_that_the_agent_is_stopped_when_the_version_returned_to_was_never_live(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """Version 2 was live and was stopped, then the owner returned to version 1: "Not live yet." left out that the agent is stopped."""
    from agentogami.hosts.golive import GOLIVE_VAR, GoLive
    from tests.hosts.test_golive import Exporter, serve_with_deployer
    monkeypatch.setenv(GOLIVE_VAR, str(tmp_path / 'spool'))
    packages = Exporter()
    monkeypatch.setattr(GoLive, 'exporter', property(lambda self: packages))
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, _replies)

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            async def live_step():
                serve_with_deployer(tmp_path, provider_label='gateway')
                await _read(api, wid, 'next')   # the page reads the server's receipt back
                [step] = [step for step in (await _read(api, wid, 'blueprint'))['steps'] if step['key'] == 'live']
                return step['state'], step['summary']
            await _two_typed_builds(api, kernel, wid, seen)
            assert await live_step() == ('unavailable', 'Not live yet.')
            assert (await _go_live(api, wid, 'two')).status_code == 200
            assert (await live_step())[0] == 'verified'
            stopped = await api.post(f'/api/workspaces/{wid}/designer/live/stop', headers=_headers(), json={'request_id': 'stop-1'})
            assert stopped.status_code == 200, stopped.text
            assert await live_step() == ('unavailable', 'Stopped. Start it again from the review.')
            await _return_to(api, wid, 1, 'back-to-1')
            assert await live_step() == ('unavailable', 'Your agent is stopped. This version is not live yet.')
    on_the_host(brain_client, scenario())
