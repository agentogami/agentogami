"""H1-06 (review 2026-10-26; design §7.3; docs/REFERENCE-PARAMETERS.md "in-turn tool fan-out cap"): the tool calls of one
model response run at most `MAX_PARALLEL_TOOL_CALLS` (8) at once.

The SDK starts one task per call of a response (`_agent_graph.py:_call_tools`), and reads take no run lock, so a response
with 40 reads put 40 units of work on the process's one connection pool at the same moment: the pool that lease renewals,
the API and every other claimed run share. Hermes caps a batch at 8 workers (`agent/tool_executor.py:_MAX_TOOL_WORKERS`).

The cap is per run (a run executes one response's calls at a time, so per run is per turn). The calls over the cap wait
for a slot, and run, in the order they were emitted as far as the loop starts them. Writes take a slot like any call: they
run in parallel up to the cap and are serialised only by the per-run admission lock. Only a history consumer, an
`_agentogami_ordered_writer` tool and the delegate are sequential (the SDK's flag); Hermes's "a batch with a write runs one
call at a time" is adopted only for the tools that write a task's files, otherwise an existing gap (H2-05).

Offline: 00.6's scripted model, on the read-path harness of `test_read_path.py`.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart

from agentogami.kernel.dispatch import KernelToolCapability
from agentogami.kernel.dispatch.capability import MAX_PARALLEL_TOOL_CALLS
from test_read_path import _deps, _read, _returns, _spec


class _Load:
    """A read whose body counts how many bodies are running at once."""

    def __init__(self, work_s: float = 0.01) -> None:
        self.work_s = work_s
        self.live = 0
        self.peak = 0
        self.started: list[str] = []

    async def lookup(self, ctx: RunContext[Any], q: str) -> str:
        self.live += 1
        self.peak = max(self.peak, self.live)
        self.started.append(q)
        try:
            await asyncio.sleep(self.work_s)  # the work: a query or a file read
        finally:
            self.live -= 1
        return f"found {q}"


def _batch(n: int) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart("lookup", {"q": f"q{i}"}, tool_call_id=f"call-{i}") for i in range(n)])


def test_the_cap_is_hermes_eight() -> None:
    """REFERENCE-PARAMETERS "in-turn tool fan-out cap": 8, OBSERVED (hermes `_MAX_TOOL_WORKERS`)."""
    assert MAX_PARALLEL_TOOL_CALLS == 8


def test_a_wide_batch_of_reads_runs_at_most_the_cap_at_once() -> None:
    """The review's case: a response with 40 reads. All 40 run and answer, in the order they were emitted, but never
    more than 8 bodies at a time."""
    load = _Load()
    read = _read([_batch(40), "done"], _spec(), function=load.lookup)
    result = read.run(_deps("lookup"))
    assert result.output == "done"
    returns = _returns(result.all_messages())
    assert [part.tool_call_id for part in returns] == [f"call-{i}" for i in range(40)]
    assert [part.content for part in returns] == [f"found q{i}" for i in range(40)]
    assert len(load.started) == 40
    assert load.peak == MAX_PARALLEL_TOOL_CALLS  # parallel still: the cap is reached, never passed


def test_a_batch_within_the_cap_runs_all_at_once() -> None:
    load = _Load()
    read = _read([_batch(5), "done"], _spec(), function=load.lookup)
    assert read.run(_deps("lookup")).output == "done"
    assert load.peak == 5


def test_the_cap_is_per_response_not_per_run() -> None:
    """The slots of one response are free again for the next: two responses of 8 each run 8 at a time."""
    load = _Load()
    read = _read([_batch(8), _batch(8), "done"], _spec(), function=load.lookup)
    assert read.run(_deps("lookup")).output == "done"
    assert load.peak == 8 and len(load.started) == 16


def test_calls_waiting_for_a_slot_do_not_run_once_the_run_has_stopped() -> None:
    """A call that waits for a slot sees the run's stop signal when it gets one: the first call stops the run, and the
    calls still waiting are answered with the skipped-call text, not run (design §7.1 L574-577)."""
    load = _Load()
    deps = _deps("lookup")

    async def stopping(ctx: RunContext[Any], q: str) -> str:
        if q == "q0":
            deps.stop.set("tool_calls")
        return await load.lookup(ctx, q)

    read = _read([_batch(20), "done"], _spec(), function=stopping)
    result = read.run(deps)
    returns = _returns(result.all_messages())
    assert len(returns) == 20
    ran = [part for part in returns if isinstance(part, ToolReturnPart) and "found" in str(part.content)]
    skipped = [part for part in returns if "was skipped: the run stopped (tool_calls)" in json.dumps(part.content)]
    assert len(ran) == len(load.started) and len(ran) < 20
    assert len(ran) + len(skipped) == 20
    assert load.peak <= MAX_PARALLEL_TOOL_CALLS


def test_the_cap_can_be_set_per_capability() -> None:
    """The cap is a field of the kernel capability (default 8), so a host or a test can set another."""
    load = _Load()
    read = _read([_batch(12), "done"], _spec(), function=load.lookup)
    kernel: KernelToolCapability = read.kernel
    assert kernel.max_parallel_calls == MAX_PARALLEL_TOOL_CALLS
    kernel.max_parallel_calls = 3
    assert read.run(_deps("lookup")).output == "done"
    assert load.peak == 3


def test_a_nested_call_takes_no_slot_of_its_own() -> None:
    """A governed call made from a tool body (a `run_code` child, or a read that calls another tool) runs inside the
    slot of the call that made it. With one slot held by the parent, the nested call goes through at once, where a
    sibling call of the response waits: a nested call that waited for a slot would wait on its own parent."""
    from types import SimpleNamespace

    from agentogami.kernel.dispatch.capability import _authorized

    read = _read(["unused"], _spec(), function=_Load().lookup)
    kernel: KernelToolCapability = read.kernel
    kernel.max_parallel_calls = 1
    ctx = SimpleNamespace(run_id="run-1", deps=_deps("lookup"))

    async def go() -> tuple[bool, bool]:
        async def took(call_id: str) -> bool:
            try:
                async with asyncio.timeout(0.2):
                    async with kernel._turn_slot(ctx, ToolCallPart("lookup", {}, tool_call_id=call_id)):  # type: ignore[arg-type]
                        return True
            except TimeoutError:
                return False

        async with kernel._turn_slot(ctx, ToolCallPart("lookup", {}, tool_call_id="parent")):  # type: ignore[arg-type]
            sibling = await took("sibling")
            with _authorized(object()):  # type: ignore[arg-type]
                nested = await took("nested")
        return sibling, nested

    sibling, nested = asyncio.run(go())
    assert (sibling, nested) == (False, True)
