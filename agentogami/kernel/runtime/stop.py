"""`RunStop`, runtime's stop signal (contracts' `StopSignal`; design section 7.1 "Stopping rule" L574-577;
runtime-hosts.md section 5 rows 02.32 and 02.33).

One per run segment, in its `RunDeps.stop`. A refusal sets it (02.32's frontier: a `Refused` tool-call count,
`tool_calls`, or the no-progress stop, `no_progress`; later budget, dispatch and cancel), with the reason the
segment ends for. `execute` reads it before each model request and sends no further request once it is set
(02.33 ends the segment there with its status). Dispatch refusing new calls once it is set is 02.74's.

One event loop owns a run, so it holds a plain flag and no lock.
"""

from __future__ import annotations

__all__ = ["RunStop"]


# Pattern from hermes-agent@0a374d167 agent/turn_iteration_prep.py:begin_iteration (L359-365: the loop reads
# `agent._interrupt_requested` before each model call and breaks out of it) and agent/interrupt_control.py:
# interrupt (L115-125, the flag a caller sets), with changes: the flag lives in the run's deps, not on the
# agent, and keeps the FIRST reason it was set with, where Hermes's interrupt overwrites the pending message:
# the first refusal is the one the segment ends for, and a later one (a second refusal in the same unit)
# cannot rename it.
class RunStop:
    """The run's stop signal: `set(reason)` sets it and keeps the first reason; `is_set()`; `reason()`, `None`
    until it is set."""

    __slots__ = ("_reason",)

    def __init__(self) -> None:
        self._reason: str | None = None

    def set(self, reason: str) -> None:
        """Set the signal with `reason`, a non-empty string; a signal already set keeps its first reason."""
        if not isinstance(reason, str) or not reason:
            raise ValueError("a stop reason is a non-empty string")
        if self._reason is None:
            self._reason = reason

    def is_set(self) -> bool:
        return self._reason is not None

    def reason(self) -> str | None:
        return self._reason

    def _acknowledge_progress(self) -> None:
        """Runtime's private acknowledgement of the bound admission COMMIT (03.07)."""
        if self._reason != "no_progress":
            raise RuntimeError("no-progress acknowledgement cannot clear another stop")
        self._reason = None

    def __repr__(self) -> str:
        return f"RunStop(reason={self._reason!r})"
