"""Only a test world's kernel reaches a `world:` memory namespace, and only there does the world's own person count as a
person who may write their notes. No database: the rules are pure, and the real flows are tests/hosts/test_selftest_memory.py
(a self-test) and tests/capabilities/test_memory_pg_host.py (the served agent and the try-out, unchanged)."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from agentogami.contracts import GuardViolation, PrincipalKind
from agentogami.capabilities.memory.pg_store import MemoryStoreError, WORLD_PREFIX, world_namespace
from agentogami.hosts.memory import MemoryHost, _BoundPgMemory

WORLD = NS(scope=NS(client_id='c1', tenant_id='t1', subject_id='u1', workspace_id='ws_000000000001'))


def _host(world=None, store=None):
    return MemoryHost(store, pg=object(), units=None, fence=None, authority=None, clock=None, world=world)


def _identity(session, parent=None):
    return NS(session_id=session, parent_run_id=parent)


def _run(subject='u1', parent=None, kind=PrincipalKind.USER, tenant='t1'):
    return NS(parent_run_id=parent, principal=NS(client_id='c1', tenant_id=tenant, subject_id=subject, kind=kind))


@pytest.mark.parametrize('session', ['agent:world:eval_' + 'a' * 32, 'agent:world:', 'agent:WORLD:x', 'agent:world:trial:x'])
def test_no_session_outside_a_world_selects_a_world_namespace(session):
    """Attack: a try-out session named so that `agent:<x>` would read a world's rows (`world:<case session>`) is refused, on the
    served host and on the brain's host alike, before any store call."""
    for host in (_host(), _host(store=object())):
        with pytest.raises(GuardViolation):
            host._namespace(_identity(session))
        with pytest.raises(GuardViolation):
            _BoundPgMemory(host, _identity(session), [], None)


def test_outside_a_world_the_namespaces_are_as_before():
    host = _host()
    assert host._namespace(_identity('eval_' + 'a' * 32)) == ''            # a case session id on a served host is just a session
    assert host._namespace(_identity('session_x')) == ''
    assert host._namespace(_identity('agent:ws_000000000001')) == 'ws_000000000001'
    assert host._namespace(_identity('world:eval_x')) == ''                # a session NAMED world:... is a served session
    brain = _host(store=object())                                          # the brain's own runs keep their file folders
    assert not brain._uses_pg('brain:ws_1') and brain._uses_pg('agent:ws_1')


def test_a_world_kernel_names_its_case_session_and_never_the_live_namespaces():
    host = _host(WORLD, store=object())
    assert host._namespace(_identity('eval_abc')) == 'world:eval_abc' == world_namespace('eval_abc')
    # whatever the session is called, the world's namespace is derived from it, never '' or a workspace's
    assert host._namespace(_identity('agent:ws_000000000001')) == 'world:agent:ws_000000000001'
    assert host._uses_pg('eval_abc') and host._uses_pg('brain:ws_1')       # a world never uses the brain's file folders
    with pytest.raises(GuardViolation):                                     # a helper's child run holds no world memory
        host._namespace(_identity('child_run1', parent='run0'))
    with pytest.raises(MemoryStoreError):
        world_namespace('')
    assert WORLD_PREFIX == 'world:'


def test_only_the_worlds_own_person_counts_as_a_person_session_and_only_in_a_world():
    world = _host(WORLD)
    assert world._world_person(_run())
    for run in (_run('u2'), _run(tenant='t2'), _run(parent='run0'), _run(kind=PrincipalKind.TRIGGER),
                _run(kind=PrincipalKind.SERVICE)):
        assert not world._world_person(run), run
    # outside a world the rule never applies: the served host's and the try-out's person sessions are decided as before
    assert not _host()._world_person(_run())
    assert not _host(store=object())._world_person(_run())


def test_a_world_memory_host_needs_the_postgres_store():
    with pytest.raises(ValueError):
        MemoryHost(object(), pg=None, units=None, fence=None, authority=None, clock=None, world=WORLD)


def test_the_unchanged_person_session_still_refuses_an_unclassified_run_outside_a_world(monkeypatch):
    """Pin of the guard leaves alone: a root USER run that is no authenticated human session and no signed-in visitor is
    no person session (its writes are filtered out), exactly as before."""
    from agentogami.hosts import memory as module
    calls = []

    async def no_human(uow, run):
        calls.append(run)
        return False
    monkeypatch.setattr(module, 'human_session', no_human)   # the outbox read it does; no database here
    run = _run()
    assert asyncio.run(MemoryHost._person_session(None, run)) is False
    assert asyncio.run(_host()._may_write_own(None, run)) is False
    assert asyncio.run(_host(WORLD)._may_write_own(None, run)) is True
    visitor = _run('widget-user:abc')
    assert asyncio.run(_host()._may_write_own(None, visitor)) is True
    assert calls
