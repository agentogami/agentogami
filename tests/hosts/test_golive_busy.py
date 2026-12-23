"""A Go live that meets a busy workspace is answered "busy", never "this request already belongs to another decision" or a
refusal Studio reads as "this version changed".

`WorkspaceBusy` (the writer's bounded wait ran out) is a `ValueError`, so every `except ValueError` of the Go live path took it for
a reused request id. Here another process really holds the workspace's writer (its OS lock) while the person clicks, on the
designer's routes and on the start and stop routes. The attack half: nothing is recorded, and a click that does reuse a request id
for another decision is still refused as before.
"""
import contextlib
import fcntl
import os
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from starlette.exceptions import HTTPException

from agentogami.hosts.api import _busy
from agentogami.hosts.golive import golive_router
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, SERVING_SUBJECT, SPEC_SUBJECT, SpecApprovals
from brain.ext.workspace import WorkspaceBusy
from tests.capabilities.test_quality_report_rollup import V1
from tests.hosts.test_approve_and_go_live_one_click import one_click
from tests.hosts.test_brain_designer_review import events
from tests.hosts.test_d780_go_live_after_build import ALICE, _built, app_of
from tests.hosts.test_golive import click, golive_of, run
from tests.hosts.test_golive_deployer import SPEC
from tests.hosts.test_quality_named_risk import Authority, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

BUSY = 'The workspace is busy; try again shortly.'


@contextlib.contextmanager
def held_writer(store, wid):
    """Another process's writer: the workspace's OS lock, held."""
    fd = os.open(store._find(wid) / '.writer.lock', os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def test_a_busy_writer_is_never_reported_as_another_decision(owned):
    products, store, wid, alice = owned
    approvals = SpecApprovals(products, Authority(alice), subject=DELIVER_SUBJECT)

    async def decide(decision='confirm'):
        await approvals.decide(alice, wid, V1, decision=decision, request_id='d1')

    with held_writer(store, wid), pytest.raises(WorkspaceBusy):
        run(decide())
    assert events(store, wid, DELIVER_SUBJECT) == []
    run(decide())
    with pytest.raises(HTTPException) as refused:      # the real reuse is still refused as before
        run(decide('reject'))
    assert (refused.value.status_code, refused.value.detail) == (409, 'This request already belongs to another decision.')


def test_reading_an_approval_of_a_busy_workspace_says_busy(owned):
    products, store, wid, alice = owned
    approvals = SpecApprovals(products, Authority(alice))
    with held_writer(store, wid), pytest.raises(WorkspaceBusy):
        run(approvals.state(alice, wid, V1))


@pytest.mark.postgres
def test_the_go_live_click_on_a_busy_workspace_is_answered_busy_and_records_nothing(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    _built(monkeypatch, store, wid, alice, V1, approved=False)

    async def scenario(engine):
        async with app_of(engine, products, alice) as client:
            client._transport.app.add_exception_handler(WorkspaceBusy, _busy)   # as api.py registers it for the product app
            with held_writer(store, wid):
                approval, _ = await one_click(client, wid, V1.spec_hash)
                deliver = await client.post(f'/api/workspaces/{wid}/designer/deliver', headers=ALICE,
                                            json={'spec_hash': V1.spec_hash, 'request_id': 'deliver-busy'})
            for answer in (approval, deliver):
                assert (answer.status_code, answer.json()['detail']) == (503, BUSY)
        assert events(store, wid, SPEC_SUBJECT) == [] and events(store, wid, DELIVER_SUBJECT) == []
    state_db.run(scenario)


@pytest.mark.parametrize('route,body', [('start', {'request_id': 's1', 'origins': []}), ('stop', {'request_id': 's1'})])
@pytest.mark.parametrize('held_at', ['the whole request', 'the record'])
def test_start_and_stop_of_a_busy_workspace_are_answered_busy_and_record_nothing(tmp_path, owned, route, body, held_at):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    if held_at == 'the record':     # the writer is free for the reads and busy exactly when the person's record is written
        record = golive._record

        def record_while_held(*args):
            with held_writer(store, wid):
                return record(*args)
        golive._record = record_while_held

    class Auth:
        def authenticate(self, request, allow_query_token=False):
            return alice

    app = FastAPI()
    app.include_router(golive_router(golive, Auth()))
    app.add_exception_handler(WorkspaceBusy, _busy)

    async def post():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as client:
            return await client.post(f'/api/workspaces/{wid}/designer/live/{route}', headers=ALICE, json=body)

    if held_at == 'the whole request':
        with held_writer(store, wid):
            answer = run(post())
    else:
        answer = run(post())
    assert (answer.status_code, answer.json()['detail']) == (503, BUSY), answer.text
    assert events(store, wid, SERVING_SUBJECT) == []


def test_studio_holds_the_hosts_own_two_sentences():
    """Studio tells "the version changed" and "busy" apart by the host's fixed sentences; a reworded one must be reworded in both."""
    root = Path(__file__).resolve().parents[2]
    for sentence, host, studio in (
            (BUSY, 'agentogami/hosts/api.py', 'ui/src/components/liveErrorLine.ts'),
            ('The specification changed. Read the current review before answering.', 'agentogami/hosts/brain_designer.py',
             'ui/src/components/cards/useGoLive.ts')):
        assert sentence in (root / host).read_text() and sentence in (root / studio).read_text(), sentence
