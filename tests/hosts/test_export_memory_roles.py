"""An agent designed with memory offers memory to the people it serves, whether or not it
also has an approval rule, and its self-test offers exactly what its staff hold live.

Before: `client_export.exported_policy` keeps the designing roles when an approval rule stays (a hand-off, a shop, connector or
designed write); the staff then hold the `client` role, whose ceiling (the brain's) names no memory scope, so live staff of an
internal agent with `[handoff, memory]` had no memory tool, while the self-test world gave its person `memory.read`/`memory.write`
. Now every kept non-visitor role of a spec with memory also holds the two memory scopes, and nothing else changes: a
visitor role gains nothing, and an agent without memory exports the policy it exported before.

Live staff are computed as the served deployment builds them (`golive_deployer`: the first declared role that is not the
visitor's, else `client`, with `STAFF_SCOPES`); the world's person as the self-test kernel does (`TestWorldHost.world_authority`,
the owner holding the designing `client` role).
"""
import asyncio

import pytest

from test_client_export_guards import export_inputs  # noqa: F401  (fixture)
from test_golive_start_refusal import BRAIN_OWNER, BRAIN_SCOPES, _brain_policy, designed
from agentogami.contracts import AgentSpec, PolicySpec, Principal, PrincipalKind
from agentogami.capabilities.quality.models import QualityScope
from agentogami.hosts import test_world as world
from agentogami.hosts.client_export import VISITOR_ROLE, exported_policy, visitor_scopes
from agentogami.hosts.golive_deployer import STAFF_SCOPES
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.policy.scopes import scopes_for

MEMORY = frozenset({'memory.read', 'memory.write'})
EMAIL = {'account': 'bakery_mail', 'allowed_recipients': ['@client.example']}
RULE = {'reviewers': {'role': 'client', 'not_requester': False}}
SCOPE = QualityScope(client_id='c1', tenant_id='t1', subject_id='u1', workspace_id='ws_000000000001')


def _shapes(export_inputs):
    """(name, spec, export kwargs) of the five shapes the coordinator named."""
    designing = _brain_policy()
    write_policy = {**designing, 'approvals': {**designing['approvals'], 'book_table': RULE}}
    out = []
    for name, capabilities, audience, policy, kwargs in (
            ('memory', {'memory': {}}, 'internal', None, {}),
            ('email+memory', {'email': EMAIL, 'memory': {}}, 'internal', None, {'connector_writes': True}),
            ('handoff+memory', {'handoff': {}, 'memory': {}}, 'internal', None, {}),
            ('designed-write+memory', {'memory': {}}, 'internal', write_policy, {'own_tools': frozenset({'book_table'})}),
            ('customer handoff+memory', {'handoff': {}, 'memory': {}}, 'customer', None, {})):
        spec, _ = designed(export_inputs, capabilities=capabilities, audience=audience, policy=policy)
        if audience == 'customer':
            kwargs = {**kwargs, 'visitor': visitor_scopes(spec, BRAIN_OWNER, BRAIN_SCOPES)}
        out.append((name, spec, {'audience': audience, **kwargs}))
    return out


def _live_staff(policy):
    exported = PolicySpec.model_validate(policy)
    roles = [role for role in exported.roles if role != VISITOR_ROLE][:1] or ['client']
    return scopes_for(STAFF_SCOPES, roles, exported)


class _Owner:
    async def current(self, client_id, tenant_id, subject_id):
        if (client_id, tenant_id, subject_id) != ('c1', 't1', 'u1'):
            return None
        return CurrentIdentity(Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER,
                                         scopes=frozenset({'tools.read'})), frozenset({'client'}), client_staff=True)


def _world_person(spec):
    host = world.TestWorldHost.__new__(world.TestWorldHost)
    host.scope = SCOPE
    return asyncio.run(host.world_authority(_Owner(), spec).current('c1', 't1', 'u1')).principal.scopes


def test_d731_live_staff_hold_memory_with_or_without_an_approval_rule_and_the_world_holds_the_same(export_inputs):
    for name, spec, kwargs in _shapes(export_inputs):
        policy = exported_policy(spec, BRAIN_OWNER, **kwargs)
        live = _live_staff(policy) & MEMORY
        assert live == MEMORY, (name, policy['roles'], sorted(policy['approvals']))
        assert _world_person(spec) & MEMORY == live, name


def test_d731_a_kept_role_gains_only_the_two_memory_scopes_and_the_visitor_role_gains_nothing(export_inputs):
    """Attack: the export adds exactly `memory.read` and `memory.write` to each kept role that is not the visitor's, only for a
    spec with memory; the visitor's role is the list it was given, unchanged."""
    for name, spec, kwargs in _shapes(export_inputs):
        policy = exported_policy(spec, BRAIN_OWNER, **kwargs)
        if not policy['roles']:
            continue    # nothing kept: an empty `roles` narrows nothing, and the staff grant holds the memory scopes
        designing = spec.policy.model_dump(mode='json')['roles']
        for role, scopes in policy['roles'].items():
            if role == VISITOR_ROLE:
                assert scopes == list(kwargs['visitor']), name
                continue
            assert scopes[:len(designing[role])] == list(designing[role]), (name, role)
            assert set(scopes) - set(designing[role]) == MEMORY - set(designing[role]), (name, role, scopes)
    assert any(exported_policy(spec, BRAIN_OWNER, **kwargs)['roles'] for _, spec, kwargs in _shapes(export_inputs))


@pytest.mark.parametrize('capabilities,audience', [({'handoff': {}}, 'internal'), ({'handoff': {}}, 'customer'),
                                                   ({'email': EMAIL}, 'internal'), ({'retrieval': {'index': 'docs'}}, 'internal')])
def test_d731_an_agent_without_memory_exports_the_policy_it_exported_before(export_inputs, capabilities, audience):
    """Byte for byte: its kept roles are the designing roles as they were, the visitor's is its list, and its approvals are
    those kept. Before `exported_policy` copied the kept roles unchanged; it still does without memory."""
    spec, _ = designed(export_inputs, capabilities=capabilities, audience=audience)
    visitor = visitor_scopes(spec, BRAIN_OWNER, BRAIN_SCOPES) if audience == 'customer' else None
    policy = exported_policy(spec, BRAIN_OWNER, audience=audience, visitor=visitor,
                             connector_writes='email' in capabilities)
    designing = spec.policy.model_dump(mode='json')
    expected = dict(designing['roles']) if policy['approvals'] else {}
    if audience == 'customer' and visitor is not None and expected:
        expected[VISITOR_ROLE] = list(visitor)
    assert policy['roles'] == expected
    assert not any(MEMORY & set(scopes) for scopes in policy['roles'].values())
    assert {key: value for key, value in policy.items() if key not in ('roles', 'approvals')} == {
        key: value for key, value in designing.items() if key not in ('roles', 'approvals')}
