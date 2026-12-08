"""05.53 F6/F5 plumbing: the derived widget identity in the authority, and the worker's segment binding hook."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from agentogami.contracts import PolicySpec, Principal
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.delivery import WidgetConfig
from agentogami.hosts.delivery_widget import USER_PREFIX, VISITOR_PREFIX, widget_identity
from agentogami.hosts.worker import Worker
from agentogami.kernel.policy.authority import CurrentIdentity

WIDGET = WidgetConfig.model_validate({
    'public_key': 'pk_test_0123456789abcdef', 'allowed_origins': ['https://shop.example.com'], 'account': 't1',
    'scopes': ['woocommerce.read'], 'roles': ['customer'], 'session_secret': {'secret': 'w/s'}})
POLICY = PolicySpec.model_validate({'roles': {'customer': ['woocommerce.read', 'woocommerce.write']}})


def derived(client='c1', tenant='t1', subject=USER_PREFIX + '17'):
    return widget_identity(client, WIDGET, POLICY, tenant, subject)


def test_a_widget_identity_is_a_customer_and_only_the_widgets_account_and_prefixes():
    found = derived()
    assert found.client_staff is False and found.principal.kind.value == 'user'
    assert found.principal.scopes == frozenset({'woocommerce.read'}), 'the config grants; the spec\'s roles only narrow'
    assert found.principal.subject_id == 'widget-user:17' and found.roles == frozenset({'customer'})
    assert derived(subject=VISITOR_PREFIX + 'abc') is not None
    for subject in ('u1', 'staff1', 'widget-', 'user:17', ''):
        assert derived(subject=subject) is None, subject
    assert derived(tenant='t2') is None, 'another account is not the widget\'s'


def test_the_authority_resolves_derived_identities_and_never_as_staff_or_over_a_table_identity():
    table = CurrentIdentity(Principal(client_id='c1', tenant_id='t1', subject_id='staff1', kind='user', scopes=frozenset({'x'})),
                            frozenset({'supervisor'}), True)
    staff_flagged = lambda c, t, s: CurrentIdentity(table.principal.model_copy(update={'subject_id': s}), frozenset(), True)
    authority = Authenticator((), identities=[table], dynamic=lambda c, t, s: derived(c, t, s) if c == 'c1' else None)

    async def go():
        assert await authority.current('c1', 't1', 'staff1') is table, 'a table identity is never replaced'
        visitor = await authority.current('c1', 't1', 'widget-user:17')
        assert visitor is not None and visitor.client_staff is False
        assert await authority.current('c2', 't1', 'widget-user:17') is None
        assert await authority.current('c1', 't1', 'nobody') is None
        flagged = Authenticator((), dynamic=staff_flagged)
        assert await flagged.current('c1', 't1', 'sneaky') is None, 'a derived source can never mint client staff'
        assert await Authenticator((), identities=[table]).current('c1', 't1', 'widget-user:17') is None, 'no source, no identity'
    asyncio.run(go())


class FakeRuntime:
    def __init__(self, binder=None, fail=False):
        self.events, self.fail = [], fail
        if binder is not None:
            self._segment_binding = binder

    async def execute(self, lease):
        self.events.append('execute')
        if self.fail:
            raise RuntimeError('segment failed')

    async def renew(self, *args, **kwargs):
        return None


def lease():
    return SimpleNamespace(run_id='run_1', generation=1, segment_id='seg_1', scope=None)


def test_the_worker_runs_each_segment_inside_the_runtimes_binding_and_retires_it_on_failure():
    events = []

    @asynccontextmanager
    async def binder(item):
        events.append(('bind', item.run_id))
        try:
            yield
        finally:
            events.append(('retire', item.run_id))

    async def go(fail):
        runtime = FakeRuntime(binder, fail=fail)
        runtime.events = events
        worker = Worker(runtime, renew_every_s=1000)
        try:
            await worker._run(lease())
        except RuntimeError:
            pass
    asyncio.run(go(False))
    assert events == [('bind', 'run_1'), 'execute', ('retire', 'run_1')]
    events.clear()
    asyncio.run(go(True))
    assert events == [('bind', 'run_1'), 'execute', ('retire', 'run_1')], 'a failed segment still retires its binding'


def test_a_runtime_without_a_binding_runs_as_before():
    runtime = FakeRuntime()
    asyncio.run(Worker(runtime, renew_every_s=1000)._run(lease()))
    assert runtime.events == ['execute']


# ---- the evaluation world's made-up customer (ladder) -------------------------------------------------------------------


def world_binding(*, parent=None, principal_subject='u1', customer=17, refuse=False):
    """`segment_binding(customer=...)` over a stub run table and a stub shop host that records what it is asked to bind."""
    from contextlib import asynccontextmanager
    from agentogami.contracts import GuardViolation, Principal, PrincipalKind
    from agentogami.hosts.delivery_widget import segment_binding
    principal = Principal(client_id='c', tenant_id='t1', subject_id=principal_subject, kind=PrincipalKind.USER,
                          scopes=frozenset({'woocommerce.read'}))
    run = SimpleNamespace(principal=principal, parent_run_id=parent, session_id='s', run_id='run_1', root_run_id='run_1',
                          policy_revision=1)
    bound = []

    @asynccontextmanager
    async def units(scope):
        yield SimpleNamespace(runs=SimpleNamespace(get=lambda run_id: _done(run)))

    async def _done(value):
        return value

    class Shop:
        def _bind_verified_customer(self, identity, who):
            from contextlib import contextmanager

            @contextmanager
            def held():
                if refuse:
                    raise GuardViolation('refused')
                bound.append(('bound', identity.run_id, who))
                try:
                    yield
                finally:
                    bound.append(('retired', identity.run_id, who))
            return held()
    return segment_binding(units, Shop(), customer=customer), bound


def run_segment(binding):
    async def go():
        async with binding(lease()):
            pass
    asyncio.run(go())


def test_an_evaluation_worlds_root_run_is_bound_to_the_worlds_customer_for_its_segment_only():
    from agentogami.hosts.delivery_widget import EVALUATION_WORLD_CUSTOMER
    binding, bound = world_binding(customer=EVALUATION_WORLD_CUSTOMER)
    run_segment(binding)
    assert bound == [('bound', 'run_1', 17), ('retired', 'run_1', 17)], 'the staff owner of the world is given the made-up customer'


def test_the_worlds_customer_is_never_given_to_a_child_run_and_a_refusal_runs_unbound():
    binding, bound = world_binding(parent='run_0')
    run_segment(binding)
    assert bound == [], 'a child run has no customer'
    binding, bound = world_binding(refuse=True)
    run_segment(binding)
    assert bound == [], 'a refused binding runs the segment unbound'


def test_without_a_world_customer_a_staff_run_is_still_never_bound():
    binding, bound = world_binding(customer=None)
    run_segment(binding)
    assert bound == [], 'only a signed visitor maps to a customer outside an evaluation world'


MEMORY_WIDGET = WidgetConfig.model_validate({
    'public_key': 'pk_test_0123456789abcdef', 'allowed_origins': ['https://shop.example.com'], 'account': 't1',
    'scopes': ['text.read', 'memory.read', 'memory.write'], 'roles': ['visitor'], 'session_secret': {'secret': 'w/s'}})
MEMORY_POLICY = PolicySpec.model_validate({'roles': {'visitor': ['text.read', 'memory.read', 'memory.write']}})


def test_person_memory_scopes_go_to_a_signed_in_visitor_and_never_to_an_anonymous_one():
    """The widget's scope list is one list for every visitor; the memory scopes are taken off the anonymous
    `widget-visitor:` grant, so the kernel offers that visitor no memory tool (a run's tools are those whose scopes its
    principal holds). A signed-in `widget-user:` visitor keeps them. The id is minted only from the HMAC-signed identity
    (tests/hosts/test_delivery_widget.py: a forged, unsigned, stale or foreign-secret identity starts nothing)."""
    signed = widget_identity('c1', MEMORY_WIDGET, MEMORY_POLICY, 't1', USER_PREFIX + '17')
    anonymous = widget_identity('c1', MEMORY_WIDGET, MEMORY_POLICY, 't1', VISITOR_PREFIX + 'abc')
    assert signed.principal.scopes == frozenset({'text.read', 'memory.read', 'memory.write'})
    assert anonymous.principal.scopes == frozenset({'text.read'}), 'an anonymous visitor holds no memory scope'
    assert signed.client_staff is False and anonymous.client_staff is False


def test_the_widget_gate_builds_the_same_principal_as_the_authority_for_every_subject():
    """The request path (`WidgetGate.principal`) and the host's authority (`widget_identity`) must agree, or a run would be
    refused as a different principal; both read `granted_scopes`."""
    from agentogami.hosts.delivery_widget import WidgetGate, granted_scopes
    for subject in (USER_PREFIX + '17', VISITOR_PREFIX + 'abc', 'widget-userx:1'):
        assert granted_scopes(MEMORY_WIDGET, subject) == (
            MEMORY_WIDGET.scopes if subject.startswith(USER_PREFIX) else ('text.read',)), subject
    gate = WidgetGate.__new__(WidgetGate)
    gate.widget, gate.kernel = MEMORY_WIDGET, SimpleNamespace(spec=SimpleNamespace(policy=MEMORY_POLICY),
                                                              host=SimpleNamespace(settings=SimpleNamespace(client_id='c1')))
    for subject in (USER_PREFIX + '17', VISITOR_PREFIX + 'abc'):
        assert gate.principal(subject) == widget_identity('c1', MEMORY_WIDGET, MEMORY_POLICY, 't1', subject).principal


def test_every_widget_scope_copy_agrees_on_the_memory_scopes():
    from agentogami.hosts import appliance, delivery
    assert {'memory.read', 'memory.write'} <= delivery.WIDGET_SCOPES
    assert appliance.WIDGET_SCOPES == delivery.WIDGET_SCOPES


def test_the_memory_hosts_visitor_prefixes_are_the_widgets_own():
    """`hosts/memory.py` spells the two prefixes itself (it must not import the widget's web stack); they must stay the
    widget's, or a signed-in visitor would lose their memory or an anonymous one gain a write."""
    from agentogami.hosts import memory
    assert memory._SIGNED_VISITOR == USER_PREFIX
    assert set(memory._VISITOR_PREFIXES) == {USER_PREFIX, VISITOR_PREFIX}
