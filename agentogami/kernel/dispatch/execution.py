"""Trusted host execution binding (03.22; design 7.3/8.3/10.3, I14).

Not a client spec or public contract. Only the host supplies implementations and
request builders; a tool's native Python body never supplies an EXECUTE result.
Real isolation, limits enforcement and durable journals remain spec 04.50-52.
"""

import asyncio
import inspect
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from agentogami.contracts import (AuthorizedAction, ExecLimits, ExecRequest, ExecResult, ExecutionBackend,
                                ExecutionBusy, ToolOutcome)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ExecutionBinding:
    backend: ExecutionBackend
    mode: Literal["isolated", "local"]
    limits: ExecLimits
    requests: Mapping[str, Callable[[AuthorizedAction], ExecRequest]]
    environment: Literal["dev", "test", "prod"]

    def __post_init__(self):
        object.__setattr__(self, "requests", MappingProxyType(dict(self.requests)))

    # Ported from deepagents@4394bcd00b8eb46e7c423939643a0dfcfb5d8773
    # libs/deepagents/deepagents/middleware/filesystem.py:supports_execution (1579-1598),
    # with changes: require an explicit trusted host binding, not a client backend
    # hint; only explicitly selected dev execution may use a local implementation.
    def permits(self, tool: str, environment: str | None = None) -> bool:
        try:
            return (self.environment in {"dev", "test", "prod"}
                    and (environment is None or environment == self.environment)
                    and (self.mode == "isolated" or self.mode == "local" and self.environment == "dev")
                    and isinstance(self.backend, ExecutionBackend)
                    and inspect.iscoroutinefunction(self.backend.run)
                    and inspect.iscoroutinefunction(self.backend.result)
                    and isinstance(self.limits, ExecLimits) and callable(self.requests.get(tool)))
        except Exception:
            return False

    async def run(self, action: AuthorizedAction, bound_s: float) -> ToolOutcome:
        """The guard calls this only after admission and both argument checks.

        Builders are trusted host mappings, not native tool bodies. The operation
        identity always comes from admission. All limits come from the host; wall
        time additionally respects the admitted remaining time. No retry/fallback.
        """
        request = await asyncio.to_thread(self.requests[action.prepared.tool], action)
        if not isinstance(request, ExecRequest):
            raise TypeError("execution request builder must return ExecRequest")
        request = ExecRequest.model_validate({**request.model_dump(mode="python"), "op_id": action.prepared.op_id})
        limits = ExecLimits.model_validate({**self.limits.model_dump(mode="python"),
                                           "wall_time_s": min(self.limits.wall_time_s, bound_s)})
        try:
            result = await self.backend.run(request, limits)
        except ExecutionBusy as refused:
            # The host refused before it journaled or started anything (admission caps, queue wait, or a
            # backend that could not start, H2-03): a proven non-effect. A refusal that carries a `model_reason`
            # (the host's own words for the model) says that; a bare busy one says busy. Any other error from the
            # backend stays an uncertain operation.
            from agentogami.kernel.dispatch.capability import _describe, _named_reason
            reason = _named_reason(refused)
            if reason is not None:
                log.warning("tool %r did not start: %s", action.prepared.tool, _describe(refused.__cause__ or refused))
            return ToolOutcome.no_effect_failure(model_result=reason or "sandbox busy, retry shortly")
        if not isinstance(result, ExecResult) or result.op_id != action.prepared.op_id:
            raise ValueError("execution result does not match the admitted operation")
        # Keep the existing sanitizer/redaction order before persistence/presentation.
        from agentogami.kernel.dispatch.capability import _clean
        result = result.model_copy(update={"stdout_excerpt": _clean(result.stdout_excerpt),
                                           "stderr_excerpt": _clean(result.stderr_excerpt)})
        receipt = result.model_dump(mode="json")
        # An observed nonzero exit is still an executed command. It never proves
        # that no side effect occurred (design 7.3/8.3, I7).
        note = limit_note(result)
        return ToolOutcome.success(receipt=receipt, model_result=receipt if note is None else {**receipt, "note": note})


# RF-19: a run that hits a limit says so in plain words the model can act on; the receipt keeps the bare facts.
# Ported in idea from hermes-agent@0a374d16 tools/code_execution_tool.py:_with_timeout_notice ("an empty result makes models
# answer as if nothing happened"), with changes: a note beside the excerpts, not text appended to them, and the same for a
# cut output and a killed process.
_TIMED_OUT = ("The run was stopped at its time limit, so its output is partial. Make the work smaller or faster, or split it "
              "into several runs.")
_KILLED = ("The process was killed by a signal (exit code {code}), most often by the memory limit. Use less memory, for "
           "example read the file in parts.")
_CUT = "The output was cut at its size limit. Print less, or write the full result to a file and read the part you need."


def limit_note(result: ExecResult) -> str | None:
    # Review M5: the killed note says the code the process really ended with (137 from Docker, -9 from a direct kill).
    notes = [text for hit, text in ((result.timed_out, _TIMED_OUT),
                                    (not result.timed_out and result.exit_code in (137, -9),
                                     _KILLED.format(code=result.exit_code)),
                                    (result.truncated, _CUT)) if hit]
    return " ".join(notes) or None
