"""Runtime.run_body never continues a run that already stored messages."""
import asyncio
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelRequest, UserPromptPart

from agentogami.contracts import GovernanceBypass
from agentogami.kernel.runtime.lifecycle import Runtime


def test_run_body_refuses_a_run_with_stored_messages_before_anything_is_sent():
    called = []

    async def body(deps):
        called.append(deps)
        return 'sent'

    async def end(*args, **kwargs):
        called.append('end')
    step = SimpleNamespace(prior=[ModelRequest(parts=[UserPromptPart('earlier segment')])], lease=None, deps=None)
    runtime = SimpleNamespace(_end=end)
    with pytest.raises(GovernanceBypass, match='stored messages'):
        asyncio.run(Runtime._drive_body(runtime, step, SimpleNamespace(), body))
    assert called == [] and step.deps is None


def test_run_body_is_a_trusted_host_callable_only():
    runtime = Runtime.__new__(Runtime)
    with pytest.raises(TypeError, match='trusted host callable'):
        asyncio.run(Runtime.run_body(runtime, SimpleNamespace(), 'not callable'))
