"""Private run-local legacy history (02.02d).

Pattern from hermes-agent@0a374d167 run_agent.py:_hydrate_todo_store and
tools/todo_tool.py:TodoStore: bounded working state belongs to one active run.
Here it contains only final dispatch results, no client schema or durable store.
SDK 1.107.1 agent/__init__.py:1569-1606 propagates wrap_run ContextVars to iter
nodes/tools; _agent_graph.py:1963 appends actual results only after a whole batch.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator

from pydantic_ai import RunContext
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from agentogami.kernel.dispatch.spill import presented, shrinks

MAX_BATCH_RESULTS = 256  # Hermes tools/todo_tool.py:MAX_TODO_ITEMS
MAX_BATCH_BYTES = 512000  # Hermes tools/todo_tool.py:MAX_TODO_RESULT_CHARS, tightened to bytes


@dataclass
class _Batch:
    response: ModelResponse | None = None
    results: list[ToolReturnPart] = field(default_factory=list)
    size: int = 0
    exhausted: bool = False

    def select(self, ctx: RunContext[Any]) -> None:
        response = next((m for m in reversed(ctx.messages) if isinstance(m, ModelResponse)), None)
        if response is not self.response:
            self.response, self.results, self.size, self.exhausted = response, [], 0, False


_ACTIVE: ContextVar[_Batch | None] = ContextVar("agentogami_legacy_batch", default=None)


@contextmanager
def history_scope() -> Iterator[None]:
    token = _ACTIVE.set(_Batch())
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def detached_history(ctx: RunContext[Any], *, sequential: bool = False) -> tuple[Any, ...]:
    batch = _ACTIVE.get()
    additions = []
    if batch is not None:
        batch.select(ctx)
        if sequential and batch.exhausted:
            raise RuntimeError("this tool batch exceeds the bounded legacy history limit")
        if batch.results:
            additions = [ModelRequest(parts=list(batch.results))]
    return tuple(copy.deepcopy([*getattr(ctx, "messages", ()), *additions]))


def accepted_result(ctx: RunContext[Any], call: ToolCallPart, result: Any, *, eligible: bool = False) -> None:
    """Publish only opted-in successful, ordered, non-spillable acknowledgments after G11.

    Research and check reports await final canonical SDK history. They must not
    authorize anything from a provisional batch that aggregate fitting may spill.
    """
    batch = _ACTIVE.get()
    if batch is None or not eligible:
        return
    batch.select(ctx)
    # Only text can seed this bounded bridge. Non-text results remain canonical
    # SDK history on the next request; no serialization of arbitrary SDK objects.
    if not isinstance(result, str) or (shown := presented(result)) is None or shrinks(shown):
        return
    size = len(result.encode("utf-8"))
    if len(batch.results) >= MAX_BATCH_RESULTS or batch.size + size > MAX_BATCH_BYTES:
        batch.exhausted = True
        return
    batch.results.append(ToolReturnPart(call.tool_name, result, tool_call_id=call.tool_call_id))
    batch.size += size
