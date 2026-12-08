"""04.63 exact original delegate callback and retained host-plan fixture.

Adapted from task_fixture.py scoped native binding; no storage or authority here. The declaration lives with its owner,
`agentogami/hosts/delegation.py` (module review F4); this is the offline checker's harness for it.
"""
from contextlib import contextmanager
from types import SimpleNamespace

from agentogami.hosts.delegation import DelegateLostResponseFixture

__all__ = ["DelegateLostResponseFixture", "setup"]


@contextmanager
def setup(fixture: DelegateLostResponseFixture, *, observer, child_started, after_terminal=None):
    """The offline checker's harness: it hands the plan a case whose `probe_factory` builds the lost-response probe when
    the plan binds (the plan no longer imports the test kit for it)."""
    from agentogami.testing.delegate_lost_response import DelegateLostResponseProbe
    plan = fixture.plan
    binding = plan.search_for(plan.parent_ref) if fixture.spec.name == "deep_search" else plan.tool_for(plan.parent_ref)
    assert binding[2] == (fixture,) and binding[0] == fixture.spec
    assert binding[1].function is fixture.callback
    assert plan.runtime is None and plan._owner is None and plan._case is None, 'delegate fixture already active'
    case = SimpleNamespace(observer=observer, child_started=child_started,
                           after_terminal=after_terminal, probe=None, spec=fixture.spec,
                           probe_factory=DelegateLostResponseProbe)
    plan._case = case
    try:
        yield case
    finally:
        plan._case = None
