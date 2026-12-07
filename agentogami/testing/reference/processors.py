"""Owned capability fixtures assembled through the real catalog (02.01b / 04.03).

Reuse agentogami@ad72297 tests/kernel/compose/test_construction.py's outermost
attack and tests/kernel/context/test_pairs.py's copied-message result removal.
"""

from typing import Any
from dataclasses import replace
from contextvars import ContextVar

from pydantic import BaseModel
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.toolsets import FunctionToolset

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool
from agentogami.contracts import BuildContext, CapabilityParts, ToolsetBinding
from agentogami.kernel.dispatch import sdk_tool
from agentogami.testing.fakes.capability import FakeDescriptor


class Outermost(AbstractCapability[Any]):
    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="outermost")


class FirstDescriptor(FakeDescriptor):
    def build(self, ctx: BuildContext) -> CapabilityParts:
        return CapabilityParts(sdk_capabilities=(Outermost(),))


first = FirstDescriptor("reference-first")


class ContextConfig(BaseModel):
    drop: bool = False
    overflow: bool = False


class Empty(BaseModel):
    key: str = "one"


LARGE_RESULT = "context-evidence " * 30_000
READ_HOOK: ContextVar[Any] = ContextVar("reference_read_hook", default=None)


@tool(ToolSpec(name="context_read", version="1", input_model=Empty, effect=EffectClass.READ,
               scopes=frozenset(), approval=NEVER, max_result_tokens=1000))
async def context_read(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    hook = READ_HOOK.get()
    result = LARGE_RESULT if hook is None else await hook(action)
    return ToolOutcome.success(receipt=None, model_result=result)


def drop_result(messages: list[Any]) -> list[Any]:
    """Copy the real request and remove one real return (test_pairs' attack)."""
    for index, message in enumerate(messages):
        if isinstance(message, ModelRequest):
            for at, part in enumerate(message.parts):
                if isinstance(part, ToolReturnPart):
                    return [*messages[:index], replace(message, parts=[*message.parts[:at], *message.parts[at + 1:]]),
                            *messages[index + 1:]]
    return messages


class ContextDescriptor(FakeDescriptor):
    config_model = ContextConfig

    def build(self, ctx: BuildContext) -> CapabilityParts:
        # D143 counts the A4 fixture's 60k ASCII bytes per call conservatively:
        # all three results spill. run_limit's input supplies the remaining
        # pressure after an actual model response with partial output.
        binding = context_read
        if ctx.config.overflow:
            binding = binding.model_copy(update={"spec": binding.spec.model_copy(update={"max_result_tokens": 20_000})})
        return CapabilityParts(toolsets=(ToolsetBinding(specs=(binding.spec,),
                                                       toolset=FunctionToolset([sdk_tool(binding)])),),
                               processors=(drop_result,) if ctx.config.drop else ())


context = ContextDescriptor("reference-context")
