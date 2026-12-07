"""The in-memory recorder the seam probes share (work item 01.11; spec 01 §5 row 01.11, §6).

One ordered log for the whole probed run, so a test can say what happened before what: the model
probe's requests, the outermost hook's records and tokens, the guard's passes and refusals, and the
callables that actually ran. Every record is appended at the moment it happens, before the step it
records goes on (design §7.3: the hook decides, then the guard checks, then the connector runs).

`record` takes any object, so a seam test can add its own marks to the same order (01.14's
frontier write, for one).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypeVar

from pydantic_ai import RunContext

E = TypeVar("E")


@dataclass(frozen=True)
class HookPass:
    """The outermost `wrap_tool_execute` admitted a tool call and minted its dispatch token
    (design §7.3 steps 1–6). Recorded before the handler runs."""

    run_id: str | None
    tool_call_id: str
    tool_name: str
    token: str


@dataclass(frozen=True)
class HookRefusal:
    """The outermost hook refused a tool call before minting a token (design §7.3 steps 1–5):
    `DispatchProbe.admit` raised, for one `ApprovalRequired` (the run pauses) or `ModelRetry` (the
    model is told). Nothing ran; a later result for the call, a denial on resume, matches this."""

    run_id: str | None
    tool_call_id: str
    tool_name: str
    reason: str


@dataclass(frozen=True)
class GuardPass:
    """The guard toolset redeemed the call's token and hands the call on (design §4.6 L362).
    Recorded before the wrapped toolset runs."""

    run_id: str | None
    tool_call_id: str | None
    tool_name: str
    token: str


@dataclass(frozen=True)
class GuardRefusal:
    """A `GuardViolation` the probes raised: the guard toolset refused a call with no valid token,
    so nothing ran (I3), or the dispatch probe refused a result other than the one its hook returned
    (G11). Kept in the ledger too, so the run fails even if a capability swallows it (G10)."""

    run_id: str | None
    tool_call_id: str | None
    tool_name: str
    reason: str


@dataclass(frozen=True)
class CallableRun:
    """A tool's callable ran: the connector boundary, where the tool census counts (design §12.5).
    Its call is known when the callable reported its `RunContext`."""

    tool_name: str
    run_id: str | None
    tool_call_id: str | None


@dataclass(frozen=True)
class ModelRefusal:
    """The model guard refused a request bound for a model other than the run's own
    (`GovernanceBypass`): a capability swapped `request_context.model` (spec 01 App. A G1)."""

    run_id: str | None
    model_name: str


@dataclass(frozen=True)
class ResponseRefusal:
    """The dispatch probe refused a model response other than the one the run's model returned,
    kept by the model guard (`GovernanceBypass`): a capability rewrote it afterwards, or changed it
    in place (spec 01 App. A G11). Or the model guard refused one it cannot record (no JSON form)."""

    run_id: str | None
    reason: str


class SeamRecorder:
    """The ordered log the probes share. Model requests appear as 00.6's `RecordedRequest`."""

    def __init__(self) -> None:
        self.events: list[object] = []

    def record(self, event: object) -> None:
        self.events.append(event)

    def of(self, kind: type[E]) -> list[E]:
        """The records of one kind, in order."""
        return [event for event in self.events if isinstance(event, kind)]

    def ran(self, tool_name: str, ctx: RunContext[Any] | None = None) -> CallableRun:
        """Called by a test's tool callable when it runs. Pass the tool's `RunContext` when it has
        one, so the census matches the run to its own call; without it (an MCP server's tool), the
        census matches by tool name and order."""
        event = CallableRun(
            tool_name,
            run_id=ctx.run_id if ctx is not None else None,
            tool_call_id=ctx.tool_call_id if ctx is not None else None,
        )
        self.record(event)
        return event
