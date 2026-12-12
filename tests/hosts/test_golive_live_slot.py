"""The plan's live-agent count at Go live and Start again counts agents that are served or on their way to being served.

An agent whose Go live FAILED (the deployer's state about its newest request says `failed`, and nothing is left running) is not a
live agent: it must not hold the one slot of a plan that allows one. Everything that is serving, starting or waiting still counts, so
two quick starts cannot both pass, and a failed attempt cannot be used to get two agents live.
No database, no model, no Docker: the deployer is its state file."""
from types import SimpleNamespace

import pytest
from developer_harness import serve_state, write_state
from starlette.exceptions import HTTPException

from agentogami.hosts.golive import StartBody
from agentogami.hosts.golive_spool import request_id_for
from tests.hosts.test_golive import click, golive_of, requests_of, run
from tests.hosts.test_golive_deployer import SPEC
from tests.hosts.test_golive_honest import Gate


@pytest.fixture
def two(tmp_path):
    """One account, two agents, a plan with room for one live agent. Both agents were put live (clicked) once."""
    from agentogami.hosts.product import ProductServices
    from tests.hosts.test_quality_named_risk import principal
    products = ProductServices(tmp_path / 'workspaces')
    alice = principal()
    first, second = products.create(alice), products.create(alice)
    golive = golive_of(tmp_path, products, alice)
    gate = Gate(allowed=1)
    golive.kernel = SimpleNamespace(_billing=gate)
    return tmp_path, products, alice, golive, gate, first, second


def go_live(parts, wid, key):
    """The person's Go live click on `wid`; returns the id of the request the host spools for it."""
    tmp_path, products, alice, golive, *_ = parts
    event = click(products.owned(alice, wid), wid, alice, key=key)['event_id']
    run(golive.after_deliver(alice, wid))
    return request_id_for(wid, event)


def deployer_says(parts, wid, rid, status, serving):
    state = serve_state(wid, spec=SPEC, status=status, serving=serving)
    write_state(parts[0] / 'spool', state.model_copy(update={'request_id': rid}))


def start(parts, wid, key):
    _, _, alice, golive, *_ = parts
    return run(golive.start(alice, wid, StartBody(request_id=key)))


def test_an_agent_whose_go_live_failed_does_not_hold_the_plans_only_live_slot(two):
    first, second = two[5:]
    rid = go_live(two, first, 'd-first')
    click(two[1].owned(two[2], second), second, two[2], key='d-second')
    deployer_says(two, first, rid, 'failed', serving=False)       # it could not start, and nothing of it runs
    view = start(two, second, 'start-second')
    assert view.status in ('starting', 'waiting'), 'the account has no live agent, so its one allowed live agent may start'
    assert len(requests_of(two[0])) == 2, 'both attempts have a request; the second is the one just made'


@pytest.mark.parametrize('status,serving', [('live', True), ('starting', False), ('failed', True), (None, False)],
                         ids=['serving', 'starting', 'failed-but-previous-version-serves', 'asked-deployer-has-not-answered'])
def test_an_agent_that_is_served_or_on_its_way_still_holds_the_slot_and_the_refusal_records_nothing(two, status, serving):
    first, second = two[5:]
    rid = go_live(two, first, 'd-first')
    if status is not None:
        deployer_says(two, first, rid, status, serving)
    click(two[1].owned(two[2], second), second, two[2], key='d-second')
    before = requests_of(two[0])
    with pytest.raises(HTTPException) as refused:
        start(two, second, 'start-second')
    assert refused.value.status_code == 402 and refused.value.detail['code'] == 'plan_required'
    assert requests_of(two[0]) == before, 'a refused start writes no request'


def test_a_failed_start_cannot_be_used_to_get_two_agents_live(two):
    """A fails, B starts, and A started again is refused while B is live or starting: the failed state of A's OLD request does not
    make room for A's NEW one, and B (just started, no answer from the deployer yet) counts as soon as it is recorded."""
    first, second = two[5:]
    rid = go_live(two, first, 'd-first')
    deployer_says(two, first, rid, 'failed', serving=False)
    click(two[1].owned(two[2], second), second, two[2], key='d-second')
    start(two, second, 'start-second')
    spooled = requests_of(two[0])
    with pytest.raises(HTTPException) as refused:
        start(two, first, 'start-first-again')
    assert refused.value.status_code == 402
    assert requests_of(two[0]) == spooled, 'the refused start of the failed agent writes nothing'
    # B is answered live: still refused. B stops counting only when it is stopped.
    [second_rid] = [name[:-5] for name in spooled if name[:-5] != rid]
    deployer_says(two, second, second_rid, 'live', serving=True)
    with pytest.raises(HTTPException):
        start(two, first, 'start-first-again-2')
