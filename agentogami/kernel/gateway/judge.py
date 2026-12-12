"""04.91 private request lifetime, not a callback on a shared model.

Like dispatch namespace authority and 04.83's copied-context fence, a captured
binding expires in place and may be used only by its original asyncio task.
The host owns the exact verification preflight; gateway still owns every hold.
"""
import asyncio
import re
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


_CATEGORY = re.compile(r'[a-z][a-z_]{0,31}')


def provider_refusal(response) -> str | None:
    """Whether the provider refused the judge's request, from the response's structure alone: None when it did not, else the
    refusal's category word (`unspecified` when the wire names none). A refusal is the SDK's `content_filter` finish (the
    anthropic wire's `refusal` stop reason, the openai wire's `content_filter`), with or without parts; its category is the
    anthropic wire's stop details (`refusal_category`), kept only when it is one short lowercase word. Never the provider's or
    the model's text. Here, beside the gateway's own reading of the same finish (`model._content_filtered`), so the judge reads
    no provider field."""
    if getattr(response, 'finish_reason', None) != 'content_filter':
        return None
    category = (getattr(response, 'provider_details', None) or {}).get('refusal_category')
    return category if isinstance(category, str) and _CATEGORY.fullmatch(category) else 'unspecified'
