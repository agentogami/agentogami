"""READ bodies for the real-runtime 02.24 SSE tests; no provider or external I/O."""
import asyncio
from dataclasses import dataclass, field

from pydantic import BaseModel

from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, tool


@dataclass
class State:
    mode: str
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    calls: list[str] = field(default_factory=list)


state: State


class Args(BaseModel):
    text: str


@tool(ToolSpec(name="text.progress", version="1", input_model=Args, effect=EffectClass.READ,
               scopes=frozenset({"text.read"}), approval=NEVER, timeout_s=30))
async def progress(action, ctx):
    return await _run(action)


@tool(ToolSpec(name="text.short", version="1", input_model=Args, effect=EffectClass.READ,
               scopes=frozenset({"text.read"}), approval=NEVER, timeout_s=0.03))
async def short(action, ctx):
    return await _run(action)


async def _run(action):
    state.calls.append(action.prepared.args["text"])
    state.entered.set()
    if state.mode == "raised":
        raise RuntimeError("failed probe")
    if state.mode == "returned":
        return ToolOutcome.success(model_result={"error": "returned failure"})
    try:
        await state.release.wait()
    except asyncio.CancelledError:
        if state.mode != "timeout":
            raise
        await state.release.wait()
    finally:
        state.finished.set()
    return ToolOutcome.success(model_result="result")


@tool(ToolSpec(name="text.denied", version="1", input_model=Args, effect=EffectClass.READ,
               scopes=frozenset({"other.read"}), approval=NEVER))
async def denied(action, ctx):
    raise AssertionError("a denied tool ran")
