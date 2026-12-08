"""04.91 private request lifetime, not a callback on a shared model.

Like dispatch namespace authority and 04.83's copied-context fence, a captured
binding expires in place and may be used only by its original asyncio task.
The host owns the exact verification preflight; gateway still owns every hold.
"""
import asyncio
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from agentogami.contracts import GovernanceBypass, RunDeps


@dataclass
class _JudgeRequest:
    model: object
    deps: RunDeps
    preflight: Callable[[], Awaitable[None]]
    task: object
    active: bool = True
    attempt_id: str | None = None

    async def check(self,model,deps):
        if not self.active or self.task is not asyncio.current_task() or self.model is not model or self.deps is not deps:
            raise GovernanceBypass('judge request lost its live exact binding')
        await self.preflight()
        if not self.active or self.task is not asyncio.current_task():
            raise GovernanceBypass('judge request expired during preflight')


_CURRENT: ContextVar[_JudgeRequest | None] = ContextVar('agentogami_judge_request',default=None)


@contextmanager
def judge_request(model,deps,preflight):
    binding = _JudgeRequest(model,deps,preflight,asyncio.current_task())
    reset = _CURRENT.set(binding)
    try:
        yield binding
    finally:
        binding.active = False
        _CURRENT.reset(reset)


def current_judge_request(model,deps):
    binding = _CURRENT.get()
    if (binding is None or not binding.active or binding.task is not asyncio.current_task()
            or binding.model is not model or binding.deps is not deps):
        raise GovernanceBypass('judge model requires its live exact request binding')
    return binding
