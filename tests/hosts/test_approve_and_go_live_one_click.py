"""Studio redesign slice 3 (owner, 2026-11-29): "Approve and go live" is ONE button on the Go live card, and its one click records both
of the person's confirmations, the approval of exactly the version shown and the Go live click on the same hash, each through its own
host route (`/designer/review/approval`, then `/designer/deliver`). Invariants 1, 3 and 6: these are the only producers of the two
`user_confirmed` events, both bound to the hash on the card.

Driven here exactly as the card sends it, over the designer's HTTP routes on Postgres (offline), with each guard tested by its attack:
a stale hash (the version changed after the card was drawn), a caller that is not the workspace's human owner (a service principal, which
is what a model or a tool acting through the API is), and a confirmation written to the ledger by anything but the host route (forged).
In every attack neither confirmation is recorded.
"""
import pytest

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, SPEC_SUBJECT, spec_subject_ref
from brain.ext.workspace import WorkspaceError
from tests.capabilities.test_quality_report_rollup import V1, V2
from tests.hosts.test_brain_designer_review import events
from tests.hosts.test_d780_go_live_after_build import ALICE, _built, app_of
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres


async def one_click(client, wid, spec_hash, key='card-1'):
    """What GoLiveCard sends for one press of "Approve and go live": the approval, then (only when it was taken) Go live, same hash."""
    approval = await client.post(f'/api/workspaces/{wid}/designer/review/approval', headers=ALICE,
                                 json={'spec_hash': spec_hash, 'decision': 'confirm', 'request_id': f'approval-{key}'})
    if approval.status_code != 200:
        return approval, None
    return approval, await client.post(f'/api/workspaces/{wid}/designer/deliver', headers=ALICE,
                                       json={'spec_hash': spec_hash, 'request_id': f'deliver-{key}'})


def test_one_click_records_the_approval_then_go_live_both_on_the_hash_shown(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice, V1, approved=False)

    async def scenario(engine):
        async with app_of(engine, products, alice) as client:
            approval, deliver = await one_click(client, wid, V1.spec_hash)
            assert approval.status_code == 200 and approval.json()['approval']['approved'] is True
            assert approval.json()['deliver']['available'] is True, 'the approval opens Go live for the same version'
            assert deliver is not None and deliver.status_code == 200 and deliver.json()['deliver']['clicked'] is True
        [approved] = events(store, wid, SPEC_SUBJECT)
        [clicked] = events(store, wid, DELIVER_SUBJECT)
        assert approved['type'] == clicked['type'] == 'user_confirmed'
        shown = spec_subject_ref(V1)   # the ledger's content address of exactly the version the card showed
        assert approved['payload']['subject_ref'] == shown and clicked['payload']['subject_ref'] == shown, 'both confirmations bind the shown version'
    state_db.run(scenario)


def test_a_stale_hash_records_neither_confirmation(state_db, owned, monkeypatch):
    """The card showed version 1; the designer built version 2 meanwhile. The old hash is refused at the first route; nothing is recorded."""
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice, V2, approved=False)

    async def scenario(engine):
        async with app_of(engine, products, alice) as client:
            approval, deliver = await one_click(client, wid, V1.spec_hash)
            assert approval.status_code == 409 and 'specification changed' in approval.json()['detail']
            assert deliver is None
            # and Go live alone on the old hash is refused too
            refused = await client.post(f'/api/workspaces/{wid}/designer/deliver', headers=ALICE,
                                        json={'spec_hash': V1.spec_hash, 'request_id': 'deliver-stale'})
            assert refused.status_code == 409
        assert events(store, wid, SPEC_SUBJECT) == [] and events(store, wid, DELIVER_SUBJECT) == []
    state_db.run(scenario)


@pytest.mark.parametrize('caller', [Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.SERVICE, scopes=frozenset()),
                                    principal('bob')], ids=['service_principal', 'another_person'])
def test_only_the_workspaces_human_owner_can_make_the_one_click(state_db, owned, monkeypatch, caller):
    """A model or a tool reaches the API as a service principal, never as the person: its "approve and go live" records nothing."""
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice, V1, approved=False)

    async def scenario(engine):
        from agentogami.contracts import GuardViolation
        async with app_of(engine, products, alice, caller=caller) as client:
            try:
                approval, deliver = await one_click(client, wid, V1.spec_hash)
            except GuardViolation as error:   # this bare app has no handler; the host's maps it to a refusal
                assert 'current human workspace owner' in str(error)
            else:
                assert approval.status_code in (403, 404, 409), approval.text
                assert deliver is None
        assert events(store, wid, SPEC_SUBJECT) == [] and events(store, wid, DELIVER_SUBJECT) == []
    state_db.run(scenario)


@pytest.mark.parametrize('subject', [SPEC_SUBJECT, DELIVER_SUBJECT])
def test_a_confirmation_written_by_anything_but_the_host_route_is_refused(owned, subject):
    """Invariant 1: a forged approval or Go live (a tool, a helper, a model's text turned into a write) never reaches the ledger."""
    products, store, wid, alice = owned
    with pytest.raises(WorkspaceError):
        store.record_event(wid, 'user_confirmed', {'subject_ref': 'sha256:' + V1.spec_hash, 'request_id': 'forged'}, subject=subject)
    assert events(store, wid, subject) == []
