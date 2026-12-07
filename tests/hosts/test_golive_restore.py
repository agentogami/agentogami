"""B3-11 (review 2026-10-26; (7); BUILD-BRIEF W5): a restore while serving serves at once only a version served before.

`tests/hosts/test_golive.py` covers the rule with a stand-in for the committed build. A real restore commits a build of its own
(a request-specific version, so a new SpecRef), and what the person put live before is recorded on the ORIGINAL build of the
restored version. This test restores through the real route over two real builds and reads the real provenance
(`GoLive._origin` -> `read_historical_build`), with the real deployer (Docker and HTTP stand-ins) over the same spool.
Postgres tests (the `api_db` fixture).
"""
import json

import pytest
from test_api import ALICE, api_db, no_network, on_the_host, serving  # noqa: F401  (fixtures)
from test_product_rollback import restore_client, versions
from wiring_harness import settings_for

from agentogami.contracts import SpecRef
from agentogami.hosts.delivery_receipt import delivered
from agentogami.hosts.golive import GOLIVE_VAR, GoLive
from agentogami.hosts.golive_spool import ServeRequest
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, SERVING_SUBJECT, record_spec_decision, spec_approval_state
from tests.hosts.test_golive import Exporter, requests_of, serve_with_deployer
from tests.hosts.test_quality_named_risk import Authority

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]


def restore_of(api_db, tmp_path_factory, monkeypatch, name, *, v1_was_live):
    """Two real builds (v1, v2); v2 is put live by the person and serves; v1 was (or was not) put live before it. Then the real
    restore route restores v1; the route's own GoLive (the spool is `AGENTOGAMI_GOLIVE_DIR`) is told. Returns what was written."""
    tmp_path = tmp_path_factory.mktemp(name)
    root = restore_client(tmp_path)
    monkeypatch.setenv(GOLIVE_VAR, str(tmp_path / 'spool'))
    out = {}

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            products, store, wid, actor, first, second, _ = await versions(api, root)
            v2 = SpecRef.model_validate(store.status(wid)['spec_ref'])
            golive = GoLive(api.kernel, products, Authority(actor), tmp_path / 'spool', exporter=Exporter())
            [v1] = golive._served_as(actor, wid, 1)
            assert v1 != v2, 'the real provenance of version 1 is readable'
            if v1_was_live:
                record_spec_decision(store, wid, actor, v1, decision='confirm', request_id='d1', subject=DELIVER_SUBJECT)
            record_spec_decision(store, wid, actor, v2, decision='confirm', request_id='d2', subject=DELIVER_SUBJECT)
            await golive.after_deliver(actor, wid)
            serve_with_deployer(tmp_path)
            assert golive.state_of(wid).serving == v2, 'version 2 serves'
            before = requests_of(tmp_path)
            restored = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                                             json={'to': 1, 'request_id': 'restore-one'})
            assert restored.status_code == 200, restored.text
            ref = SpecRef.model_validate(store.status(wid)['spec_ref'])
            assert ref not in (v1, v2), 'a restore commits a build of its own'
            out.update(v1=v1, ref=ref, before=before, after=requests_of(tmp_path),
                       serving_record=spec_approval_state(store, wid, actor, ref, subject=SERVING_SUBJECT).approved,
                       delivered=delivered(store, wid, actor, ref),
                       pending=[ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / name).read_text()))
                                for name in requests_of(tmp_path)])

    on_the_host(root, scenario())
    return out


def test_a_restore_of_a_version_put_live_before_is_served_at_once(api_db, tmp_path_factory, monkeypatch):
    out = restore_of(api_db, tmp_path_factory, monkeypatch, 'b3-11-served-before', v1_was_live=True)
    assert out['serving_record'] and out['delivered']
    [request] = out['pending']
    assert (request.kind, request.reason, request.spec_ref) == ('serve', 'restore', out['ref'])


def test_a_restore_of_a_version_never_put_live_is_committed_and_not_served(api_db, tmp_path_factory, monkeypatch):
    out = restore_of(api_db, tmp_path_factory, monkeypatch, 'b3-11-never-live', v1_was_live=False)
    assert not out['serving_record'] and not out['delivered'], 'DEFECT: the restored build was served without a Go live'
    assert out['pending'] == [] and out['after'] == out['before']


def test_a_second_restore_of_a_version_put_live_only_as_an_earlier_restore_is_served_at_once(api_db, tmp_path_factory, monkeypatch):
    """Review of W5, emergency rollback: version 1 never went live as built, but its restore R1 was put live by the person.
    Restoring version 1 again (after a trip to version 2) is served at once, because R1 is an earlier serving of version 1."""
    tmp_path = tmp_path_factory.mktemp('b3-11-second-restore')
    root = restore_client(tmp_path)
    monkeypatch.setenv(GOLIVE_VAR, str(tmp_path / 'spool'))
    out = {}

    async def restore(api, wid, to, key):
        response = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE, json={'to': to, 'request_id': key})
        assert response.status_code == 200, response.text
        return SpecRef.model_validate(response.json()['spec_ref'])

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            products, store, wid, actor, _first, _second, _ = await versions(api, root)
            v2 = SpecRef.model_validate(store.status(wid)['spec_ref'])
            golive = GoLive(api.kernel, products, Authority(actor), tmp_path / 'spool', exporter=Exporter())
            record_spec_decision(store, wid, actor, v2, decision='confirm', request_id='d2', subject=DELIVER_SUBJECT)
            await golive.after_deliver(actor, wid)
            serve_with_deployer(tmp_path)                                     # version 2 serves; version 1 never was live
            r1 = await restore(api, wid, 1, 'restore-one')
            assert requests_of(tmp_path) == [], 'version 1 was not live before: its restore is not served at once'
            record_spec_decision(store, wid, actor, r1, decision='confirm', request_id='d3', subject=DELIVER_SUBJECT)
            await golive.after_deliver(actor, wid)                            # the person presses Go live on R1
            serve_with_deployer(tmp_path)
            assert golive.state_of(wid).serving == r1
            await restore(api, wid, 2, 'restore-two')                         # version 2 was live: served at once
            serve_with_deployer(tmp_path)
            r3 = await restore(api, wid, 1, 'restore-three')                  # the emergency return to version 1
            out.update(r1=r1, r3=r3, serving_record=spec_approval_state(store, wid, actor, r3, subject=SERVING_SUBJECT).approved,
                       pending=[ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / name).read_text()))
                                for name in requests_of(tmp_path)])

    on_the_host(root, scenario())
    assert out['r3'] != out['r1'] and out['serving_record'], 'DEFECT: an emergency return to version 1 was not served'
    [request] = out['pending']
    assert (request.kind, request.reason, request.spec_ref) == ('serve', 'restore', out['r3'])
