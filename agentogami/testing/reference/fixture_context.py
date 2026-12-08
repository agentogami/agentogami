"""Owned reference probes across the worker's empty-context boundary (A2/A6).

04.62 isolates each run from ambient parent authority. These explicit test-only
bindings carry census desks and attack hooks, never dispatch or SDK authority.
"""
from contextlib import contextmanager


@contextmanager
def fixture_execution(runtime):
    """Bind this rig's selected probes only while its real execute is running."""
    from agentogami.testing.fakes.capability_conformance import CENSUS, DIRECT_WRITE
    from agentogami.testing.reference.authority import REACHED
    from agentogami.testing.reference.client.orders import ORDER_DESK
    from agentogami.testing.reference.processors import READ_HOOK

    # Hermes@0a374d167 agent/deadline.py:run_bounded_sync preserves context
    # across its worker boundary. Adaptation: an explicit fixture-only allowlist
    # instead of copy_context(), which would restore forbidden parent authority.
    bindings = [(variable, variable.get()) for variable in
                (ORDER_DESK, CENSUS, DIRECT_WRITE, READ_HOOK, REACHED)]
    original = runtime.execute

    async def execute(lease):
        tokens = [(variable, variable.set(value)) for variable, value in bindings]
        try:
            return await original(lease)
        finally:
            for variable, token in reversed(tokens):
                variable.reset(token)

    runtime.execute = execute
    try:
        yield
    finally:
        runtime.execute = original
