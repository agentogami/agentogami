"""A test world's kernel holds what the served agent grants its every caller, for the world's own person only.

The real flow (a designed hand-off agent built and self-tested by a person whose grant lacks `handoff.ask`) is
`tests/hosts/test_selftest_approved_writes.py::test_a_self_test_offers_the_hand_off_the_served_agent_has_though_the_persons_grant_lacks_its_scope`.
These pin the edges: nobody else gains a scope, the spec's roles still narrow it, and an agent without such a capability keeps
the host's authority as it is.
"""
import asyncio
from types import SimpleNamespace

from agentogami.contracts import PolicySpec, Principal, PrincipalKind
from agentogami.capabilities.quality.models import QualityScope
from agentogami.hosts.client_export import served_grants
from agentogami.hosts import test_world as world
from agentogami.hosts.test_world import _WorldAuthority
from agentogami.kernel.policy.authority import CurrentIdentity

SCOPE = QualityScope(client_id='c1', tenant_id='t1', subject_id='u1', workspace_id='ws_000000000001')
POLICY = PolicySpec(roles={'client': ('tools.read', 'handoff.ask'), 'viewer': ('tools.read',)})


class _Table:
    def __init__(self, *items):
        self.items = {(i.principal.client_id, i.principal.tenant_id, i.principal.subject_id): i for i in items}
        self.registry = 'the host registry'

    async def current(self, client_id, tenant_id, subject_id):
        return self.items.get((client_id, tenant_id, subject_id))


def _person(subject, roles=('client',), kind=PrincipalKind.USER, tenant='t1'):
    return CurrentIdentity(Principal(client_id='c1', tenant_id=tenant, subject_id=subject, kind=kind, scopes={'tools.read'}),
                           frozenset(roles), client_staff=True)


def _spec(**capabilities):
    return type('Spec', (), {'capabilities': capabilities, 'policy': POLICY, 'mcp': {}, 'tools': SimpleNamespace(modules=())})()


def _ask(authority, *key):
    return asyncio.run(authority.current(*key))


def test_the_worlds_person_holds_the_hand_off_ask_and_nobody_else_gains_a_scope():
    table = _Table(_person('u1'), _person('u2'), _person('u1', tenant='t2'), _person('svc', kind=PrincipalKind.SERVICE), _person('u3', kind=PrincipalKind.TRIGGER))
    world = _WorldAuthority(table, SCOPE, served_grants(_spec(handoff={})), POLICY)
    assert _ask(world, 'c1', 't1', 'u1').principal.scopes == frozenset({'tools.read', 'handoff.ask'})
    assert _ask(world, 'c1', 't1', 'u1').client_staff is True
    # another person of the same tenant, the same subject in another tenant, a service or a trigger: the host's answer
    for key in (('c1', 't1', 'u2'), ('c1', 't2', 'u1'), ('c1', 't1', 'svc'), ('c1', 't1', 'u3')):
        assert _ask(world, *key) is _ask(table, *key), key
    assert _ask(world, 'c1', 't1', 'nobody') is None
    assert world.registry == 'the host registry'   # every other attribute is the host's own


def test_the_spec_roles_still_narrow_the_worlds_grant():
    """A role is a ceiling: a person whose roles do not name the scope gains nothing, even in a world."""
    table = _Table(_person('u1', roles=('viewer',)))
    world = _WorldAuthority(table, SCOPE, served_grants(_spec(handoff={})), POLICY)
    assert _ask(world, 'c1', 't1', 'u1') is _ask(table, 'c1', 't1', 'u1')


def test_an_agent_without_a_served_only_capability_keeps_the_hosts_authority():
    table = _Table(_person('u1'))
    host = world.TestWorldHost.__new__(world.TestWorldHost)
    host.scope = SCOPE
    assert served_grants(_spec(retrieval={})) == frozenset()
    assert host.world_authority(table, _spec(retrieval={})) is table
    assert isinstance(host.world_authority(table, _spec(handoff={})), _WorldAuthority)


def test_d722_the_worlds_person_holds_the_memory_scopes_of_an_agent_with_memory_and_nobody_else_does():
    """The served agent gives every signed-in person `memory.read` and `memory.write` (a signed-in visitor, staff),
    which the designing ceiling (the brain's `client` role, pinned by the rollback packs) cannot name. The world's person gains
    them when they hold a role the spec defines; a person holding none of its roles, every other identity, and an agent without
    memory gain nothing."""
    table = _Table(_person('u1'), _person('u2'))
    host = world.TestWorldHost.__new__(world.TestWorldHost)
    host.scope = SCOPE
    held = host.world_authority(table, _spec(memory={}))
    assert _ask(held, 'c1', 't1', 'u1').principal.scopes == frozenset({'tools.read', 'memory.read', 'memory.write'})
    assert _ask(held, 'c1', 't1', 'u2') is _ask(table, 'c1', 't1', 'u2')
    both = host.world_authority(table, _spec(memory={}, handoff={}))
    assert _ask(both, 'c1', 't1', 'u1').principal.scopes == frozenset({'tools.read', 'handoff.ask', 'memory.read',
                                                                       'memory.write'})
    roleless = _Table(_person('u1', roles=('stranger',)))
    assert _ask(host.world_authority(roleless, _spec(memory={})), 'c1', 't1', 'u1') is _ask(roleless, 'c1', 't1', 'u1')
    assert host.world_authority(table, _spec(retrieval={})) is table
