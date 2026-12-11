"""The Go live click (05.37 Deliver) is recorded first; only then is the serve request written (golive.py)."""
import contextlib

import pytest

from agentogami.hosts.brain_designer import DeliverBody, DesignerFlow
from agentogami.hosts.spec_approval import DELIVER_SUBJECT
from tests.capabilities.test_quality_report_rollup import V1, evaluate
from tests.hosts.test_brain_designer_review import Facts, body, events, pins_of
from tests.hosts.test_quality_named_risk import committed, host, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres


class GoLive:
    configured = True     # a server that serves agents; its deployer has read nothing back yet (the live fact reads it)

    def __init__(self, store, wid):
        self.store, self.wid, self.seen = store, wid, []

    def state_of(self, wid):
        return None

    @contextlib.asynccontextmanager
    async def slot(self, actor, wid):   # The plan's live slot, held around the click (a server without billing holds nothing)
        yield

    async def after_deliver(self, actor, wid):
        # the click is already in the ledger when the request is asked for (never the other way round)
        self.seen.append(len(events(self.store, wid, DELIVER_SUBJECT)))


def test_the_serve_request_follows_the_recorded_click_and_a_second_click_only_repairs(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    golive = GoLive(store, wid)

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        evaluation = host(engine, products, alice)
        flow = DesignerFlow(evaluation, units=evaluation.units, facts=Facts(), golive=golive)
        await flow.approve(alice, wid, body(V1))
        assert golive.seen == []
        done = await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d1'))
        assert done.deliver.clicked and golive.seen == [1]
        again = await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d2'))
        assert again.deliver.clicked and golive.seen == [1, 1], 'a second click records nothing and repairs the request'
        assert len(events(store, wid, DELIVER_SUBJECT)) == 1
    state_db.run(scenario)


def test_the_go_live_click_hands_the_public_link_consent_on_after_the_record_and_an_older_click_hands_none(state_db, owned, monkeypatch):
    """The consent travels only in the person's own Go live request (`DeliverBody.public_link_notice`): it reaches the link only
    after the click is in the ledger, with that click's request id. A click without it (an older Studio) asks for no link."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    golive = GoLive(store, wid)
    consents = []

    async def link_at_golive(actor, wid_, notice, request_id, forget=None):
        consents.append((len(events(store, wid_, DELIVER_SUBJECT)), notice, request_id))
        return True
    golive.link_at_golive = link_at_golive

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        evaluation = host(engine, products, alice)
        flow = DesignerFlow(evaluation, units=evaluation.units, facts=Facts(), golive=golive)
        await flow.approve(alice, wid, body(V1))
        await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d1', public_link_notice='a' * 64))
        assert consents == [(1, 'a' * 64, 'd1')], 'after the Go live record, with its request id'
        await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d2'))
        assert consents == [(1, 'a' * 64, 'd1')], 'a click without the consent asks for no link'
    state_db.run(scenario)
