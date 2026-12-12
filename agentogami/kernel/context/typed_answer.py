"""A typed agent's answer matches its schema: the output check beside the identity check (`context/identity.py`).

An agent whose spec names an answer schema (`AgentSpec.output`) is built with `TypedAnswerCheck`. Its
`before_output_process` reads each text output with `events/answer_schema.py:check_answer`: an answer read as JSON that does
not match the schema (and, with `always`, any text that is not a JSON object) raises `ModelRetry` with the problems in words
(`retry_text`), so the SDK asks again within the run's output retries (`compose/engine.py:OUTPUT_RETRIES`, 3). There is no
second retry mechanism: the budget is the SDK's own, counted over the whole run. When the attempt being read is the last one
the budget allows (`ctx.retry` has reached `ctx.max_retries`, the output budget on the text path,
`_agent_graph.py:_build_output_run_context`), the check raises `OutputInvalid` instead, and the run fails `output_invalid`
with no answer stored. An answer that passes is handed on as its bare JSON text (the fence and the spaces taken off).

Nothing changes in how the model is called: text stays an allowed answer, and there is no output tool, strict mode or
forced tool choice. Data outputs (a question card, a work recommendation, deferred calls) are not read: they are not the
answer text.

Skipped while the run's stop is set: the step-limit summary's answer is read after the frontier set the stop
(`runtime/lifecycle.py:_frontier`), and a stopped run ends `limit_reached` or `cancelled` with its partial output, never
`completed`, so its text is no typed answer and must not turn the stop into a failure.

Its place: compose lists it right after the identity check, in the innermost tier (`compose/engine.py`); its
`before_output_process` runs for every capability in order, so no client capability can keep it from running.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.output import OutputContext

from agentogami.contracts import OutputSpec, RunDeps
from agentogami.kernel.events.answer_schema import OutputInvalid, check_answer, retry_text

__all__ = ["TypedAnswerCheck"]

log = logging.getLogger(__name__)


class TypedAnswerCheck(AbstractCapability[Any]):
    """Refuses a typed agent's answer that does not match its schema (see the module docstring)."""

    def __init__(self, output: OutputSpec) -> None:
        self.output = output

    def get_ordering(self) -> CapabilityOrdering:
        """The innermost tier, with the recovery and identity checks."""
        return CapabilityOrdering(position="innermost")

    async def before_output_process(
        self,
        ctx: RunContext[Any],
        *,
        output_context: OutputContext,
        output: Any,
    ) -> Any:
        if not isinstance(output, str):
            return output
        stop = getattr(ctx.deps, "stop", None)
        if stop is not None and stop.is_set():
            return output   # the step-limit summary, or any stopped run: never stored as a completed answer
        checked = check_answer(self.output, output)
        if not checked.problems:
            return checked.text
        deps = ctx.deps
        run_id = deps.identity.run_id if isinstance(deps, RunDeps) else None
        if ctx.retry >= ctx.max_retries:
            log.warning("a typed answer did not match its schema and the output retries are spent: run_id=%s problems=%d",
                        run_id, len(checked.problems))
            raise OutputInvalid()
        log.info("a typed answer did not match its schema, asked again: run_id=%s problems=%d", run_id, len(checked.problems))
        raise ModelRetry(retry_text(checked.problems))
