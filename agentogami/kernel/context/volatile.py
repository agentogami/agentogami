"""A client's volatile state, layer 7's port (work items 02.97 and 02.02 part b; compose-context.md section 4
"context contributions" and section 5 rows 02.97 and 02.02; design section 10.1 L981-1000 and law L5).

`VolatileState` is the port: an async function of the run's identity and the messages the request carries, which
returns the client's current state as text, or None for none. The request tail (`tail.py`) calls it before every model
request of the run. the text is stated once and kept in the conversation, in the request it was stated
with (its stored record, `events/stated.py`), and every later request sends it there again; it is stated again, after
the newest message, only when it differs from what the conversation last stated (on a tool step too: a client's text is
one section), and a text that is gone gets one line saying it no longer applies. So a text that changes on every step (a
clock, a counter, a timestamp) adds the whole text to the history on every step: put only what the model needs to see
change, keep a value that moves on every call out of it (or round it), and give a long text that changes in parts as
several short lines that change one at a time. Before the text was sent after the history on each step and never
stored. `messages` is a deep copy, as a tuple, of what the request carries as stored:
the history, then the request about to be sent, before the tail adds layers 7 and 8 and labels untrusted results. So
a client renders its per-turn state from the run's own messages, as Hermes rebuilds its todo list from the transcript
(`run_agent.py:_hydrate_todo_store` L1056-1073, `_latest_todo_response` L1075-1096; `tools/todo_tool.py` L4: "No
system-prompt mutation"), and needs no store of its own.

A deep copy, as a tuple, so the function cannot change what is sent or what is stored (the history sent is
the history stored, but for layer 7 and the labels): it cannot add, remove or replace a message, and an edit of one in
place (a part appended to it, its text changed) reaches the copy only. Every call gets a fresh copy of the request as
it came. The tuple alone was not enough (review of 7083f14, F1): the messages in it would have been the run's own
objects. Hermes hands its `pre_llm_call` hooks a shallow copy (`agent/turn_context.py:_collect_pre_llm_call_context`
L798: `conversation_history=list(messages)`) and shares its dicts; is stricter.

Benchmark: hermes-agent@0a374d167 run_agent.py:_hydrate_todo_store (L1056-1073) and _latest_todo_response
(L1075-1096): per-turn state is rebuilt from the history, walking it backwards for the newest paired result; the
`pre_llm_call` hooks get `conversation_history=list(messages)` (agent/turn_context.py L798), a copy of the list.
Changes: one client function, given the messages before each model request, in place of a store hydrated once per
turn and of optional plugin hooks; the messages are a deep copy, where Hermes's are shared; its text is stated in the
history once and again only when it changes (`tail.py`), and a raise, or a return that is not text or None, fails
the run closed.

Besides its two arguments the port may read two facts of the request's kernel state, read only: whether this request's
history is projected and whether its summary was made just now (`projection_guard.projected_now`, `summary_made_now`; the
brain's Resume block, hosts/brain_resume.py).
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TypeAlias

from pydantic_ai.messages import ModelMessage

from agentogami.contracts import RunIdentity

__all__ = ["Section", "SectionedState", "VolatileBinding", "VolatileState", "sections_of", "volatile"]

@dataclass(frozen=True)
class Section:
    """One named section of a client's layer-7 text. The request tail states a section again
    only when its text changed since the conversation last stated it, under its `name` (a stable key the client chooses,
    never a heading from data), and, when `step` is False, not on a tool step (a request that answers the model's calls):
    it waits for the client's next turn. A client returns its sections in order; plain text is one section that is stated
    on every request it changed."""

    name: str
    text: str
    step: bool = False


def sections_of(value: object, *, name: str, step: bool = True) -> list[Section]:
    """A volatile function's answer as its sections: none for None; plain text as one section named `name`; a sequence of
    `Section`s as it is. Anything else raises `TypeError`, naming its type only."""
    if value is None:
        return []
    if isinstance(value, str):
        return [Section(name, value, step)] if value else []
    if isinstance(value, (list, tuple)) and all(isinstance(item, Section) for item in value):
        return list(value)
    raise TypeError(type(value).__name__)


VolatileState: TypeAlias = Callable[[RunIdentity, tuple[ModelMessage, ...]], Awaitable[str | None]]
"""A client's volatile state for one step of a run: an async function of the run's identity and the messages the
request carries (a deep copy, as a tuple: the history as stored, then the request about to be sent) that returns the
text to send after the history (a `str`), or None for none (compose's `volatile` port, `api.volatile`)."""

SectionedState: TypeAlias = Callable[[RunIdentity, tuple[ModelMessage, ...]], Awaitable["str | Sequence[Section] | None"]]
"""What compose's `volatile` port accepts: a `VolatileState`, or a host's function that returns
its typed `Section`s (the brain's host, `hosts/brain_sections.py`). The public port (`api.volatile`, `VolatileState`) stays
text: a client's text is one section, stated whenever it changed."""


@dataclass(frozen=True)
class VolatileBinding:
    """A client's volatile function, marked with `@volatile` in one of its `tools.modules`: compose collects it as it
    collects the `ToolBinding`s `@tool` makes (`compose/tools.py:collect_volatile`) and hands `fn` to the request
    tail. `fn` is the `VolatileState`."""

    fn: VolatileState



# tools/registry.py:ToolRegistry.register (L666; its checks L678-685): a client's function is refused when it is
# declared, naming it, not when the first request calls it.
def volatile(fn: VolatileState) -> VolatileBinding:
    """Marks `async def f(identity, messages) -> str | None` as the client's volatile state (layer 7: see the module
    docstring). A client module applies it to one function; compose takes at most one per composition. Raises
    `TypeError` for a function that is not an `async def` or cannot be called with the two arguments."""
    name = getattr(fn, "__qualname__", type(fn).__name__)
    if not inspect.iscoroutinefunction(fn):
        raise TypeError(f"@volatile: {name} must be an async def")
    try:
        inspect.signature(fn).bind(None, ())
    except (TypeError, ValueError):  # ValueError: a callable whose signature cannot be read
        raise TypeError(
            f"@volatile: {name} must take two arguments, the run's identity and the request's messages"
        ) from None
    return VolatileBinding(fn=fn)
