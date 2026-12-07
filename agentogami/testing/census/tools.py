"""The tool census recorder (work item 02.70; spec 02 dispatch-policy §2 and §6 A2; design §12.5
"Census", §13.2 A2, I3).

`ToolCensus` is a `DispatchObserver` (`agentogami/kernel/dispatch/observer.py`): the real dispatch
tells it each token it mints, each call it denies, each token a guard redeems and each refusal, a
response's included. The tool's callable tells it when it runs (`ran`), at the connector boundary,
which dispatch cannot see. `check` then lists, in words, each mismatch: a callable run with no token
redeemed for its call, a token redeemed for another call or tool, a denied tool that ran, a refusal,
and a tool result with no dispatch record of its run. Records are matched one to one: equal totals
are not enough (design §12.5). An empty list is clean. 02.76 finishes A2 on it.

`record` takes any object, so a test can add its own marks, or a model probe's requests, to the
same order.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from pydantic_ai import RunContext
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolReturnPart

from agentogami.contracts import AuthorizedAction
from agentogami.testing.fakes.model import RecordedRequest

E = TypeVar("E")

EARLY_STUB = "Tool not executed - a final result was already processed."
"""The SDK's result for a call beside a final output under `end_strategy='early'`: the call never
runs and no hook sees it (`_agent_graph.py:1666–1673`, `1749–1760`)."""


@dataclass(frozen=True)
class Minted:
    """The kernel tool capability minted the call's token, before its handler ran, bound to the
    prepared action's `digest` (02.71)."""

    run_id: str | None
    tool_call_id: str | None
    tool_name: str
    token: str
    digest: str | None = None


@dataclass(frozen=True)
class Denied:
    """The capability denied the call with no token; `reason` is the result the model got."""

    run_id: str | None
    tool_call_id: str | None
    tool_name: str
    reason: str


@dataclass(frozen=True)
class Redeemed:
    """A guard redeemed the call's token and handed the call on."""

    run_id: str | None
    tool_call_id: str | None
    tool_name: str
    token: str


@dataclass(frozen=True)
class Refused:
    """A guard refused the call, or the capability refused its result (`GuardViolation`)."""

    run_id: str | None
    tool_call_id: str | None
    tool_name: str
    reason: str


@dataclass(frozen=True)
class RefusedResponse:
    """The capability refused a model response other than the one the run's model returned."""

    run_id: str | None
    reason: str


@dataclass(frozen=True)
class Ran:
    """A tool's callable ran: the connector boundary. Its call is known when it gave its context."""

    tool_name: str
    run_id: str | None
    tool_call_id: str | None


class ToolCensus:
    """The ordered log dispatch and the tools' callables write to, and its check."""

    def __init__(self) -> None:
        self.events: list[object] = []

    def record(self, event: object) -> None:
        self.events.append(event)

    def of(self, kind: type[E]) -> list[E]:
        """The records of one kind, in order."""
        return [event for event in self.events if isinstance(event, kind)]

    # The `DispatchObserver` methods.
    def minted(
        self, run_id: str | None, tool_call_id: str | None, tool_name: str, token: str, digest: str | None = None
    ) -> None:
        self.record(Minted(run_id, tool_call_id, tool_name, token, digest))

    def denied(self, run_id: str | None, tool_call_id: str | None, tool_name: str, reason: str) -> None:
        self.record(Denied(run_id, tool_call_id, tool_name, reason))

    def redeemed(self, run_id: str | None, tool_call_id: str | None, tool_name: str, token: str) -> None:
        self.record(Redeemed(run_id, tool_call_id, tool_name, token))

    def refused(self, run_id: str | None, tool_call_id: str | None, tool_name: str, reason: str) -> None:
        self.record(Refused(run_id, tool_call_id, tool_name, reason))

    def refused_response(self, run_id: str | None, reason: str) -> None:
        self.record(RefusedResponse(run_id, reason))

    def ran(self, tool_name: str, ctx: RunContext[Any] | AuthorizedAction | None = None) -> Ran:
        """Called by a tool's callable when it runs. Pass its `RunContext` when it has one, or the
        `AuthorizedAction` dispatch handed it (a native tool's, or `authorized_action()` in a legacy
        body); without either (an MCP server's tool), the run is matched by tool name and order.

        The two IDs differ. A `RunContext` gives the SDK run's ID, the one dispatch's events carry, so
        `check` alone matches the run to its call. An `AuthorizedAction`'s call key holds the kernel
        run's ID (`PreparedAction.call_key`, 02.76), so `check` alone finds no token for that run: it is
        matched through the view (`view.tool_census`, `ToolCensusView.build`), which maps the run's SDK
        run IDs to its kernel run ID."""
        if isinstance(ctx, AuthorizedAction):
            run_id, tool_call_id = ctx.prepared.call_key
        else:
            run_id = ctx.run_id if ctx is not None else None
            tool_call_id = ctx.tool_call_id if ctx is not None else None
        event = Ran(tool_name, run_id=run_id, tool_call_id=tool_call_id)
        self.record(event)
        return event

    
    # the real dispatch's, a denial answers its call with the denial's text, and the SDK's early
    # stub is accepted where it ends its run.
    def check(self, messages: Sequence[ModelMessage] = (), *, output_tools: Collection[str] = ()) -> list[str]:
        """Mismatches on the tool path, in the log's order:

        - each callable run has exactly one earlier token redeemed for its own call (for the same
          tool name when the run gave no context), and that token was minted for the same call and
          tool; a denied tool never runs;
        - each refusal, a tool's or a response's, since a governed run never reaches a guard without
          its token, nor a model response other than the model's; and when `messages`, those of
          finished runs, include that run, the run finished anyway (G10, G11);
        - each `ToolReturnPart` in `messages` answers a call of its own run dispatch minted a token
          for, or one it denied, with the denial's text; or it is the SDK's early stub
          (`EARLY_STUB`) for a call with no record, in the last request of its run. Results of
          output tools are left out: those named in `output_tools` and those the model probe saw
          offered.
        """
        mismatches: list[str] = []
        minted: dict[str, Minted] = {}
        denied = {(event.run_id, event.tool_call_id) for event in self.of(Denied)}
        unclaimed: list[Redeemed] = []
        for event in self.events:
            if isinstance(event, Minted):
                minted[event.token] = event
            elif isinstance(event, Redeemed):
                mismatches += _redeemed_mismatch(event, minted.get(event.token))
                unclaimed.append(event)
            elif isinstance(event, Ran):
                guard = _claim(unclaimed, event)
                call = event.tool_call_id if event.tool_call_id is not None else "id unknown"
                if guard is None and (event.run_id, event.tool_call_id) in denied:
                    mismatches.append(f"{event.tool_name} ran though dispatch denied it (call {call})")
                elif guard is None:
                    mismatches.append(f"{event.tool_name} ran with no dispatch token redeemed for it (call {call})")
                elif guard.tool_name != event.tool_name:
                    mismatches.append(
                        f"{event.tool_name} ran for call {call}, which the guard passed as {guard.tool_name}"
                    )
            elif isinstance(event, Refused):
                mismatches.append(f"refused {event.tool_name} (call {event.tool_call_id}): {event.reason}")
            elif isinstance(event, RefusedResponse):
                mismatches.append(f"refused a response in run {event.run_id}: {event.reason}")

        finished = {message.run_id for message in messages if message.run_id is not None}
        mismatches += [
            f"run {refusal.run_id} finished after {refusal.tool_name} (call {refusal.tool_call_id}) was refused"
            for refusal in self.of(Refused)
            if refusal.run_id in finished
        ]
        mismatches += [
            f"run {refusal.run_id} finished after a response was refused"
            for refusal in self.of(RefusedResponse)
            if refusal.run_id in finished
        ]
        return mismatches + self._results(messages, output_tools)

    def _results(self, messages: Sequence[ModelMessage], output_tools: Collection[str]) -> list[str]:
        # By run and call: a tool call ID is unique only within its run.
        hooked = {(event.run_id, event.tool_call_id) for event in self.of(Minted)}
        denials = {(event.run_id, event.tool_call_id): event for event in self.of(Denied)}
        # The SDK refuses a function tool named like an output tool (`_output.py:643`), so a name is enough.
        outputs = {*output_tools, *(t.name for r in self.of(RecordedRequest) for t in r.parameters.output_tools)}
        mismatches: list[str] = []
        for index, message in enumerate(messages):
            if not isinstance(message, ModelRequest):
                continue
            for part in message.parts:
                if not isinstance(part, ToolReturnPart) or part.tool_name in outputs:
                    continue
                key = (message.run_id, part.tool_call_id)
                if key in hooked:
                    continue
                denial = denials.get(key)
                if denial is not None:
                    if part.content != denial.reason:
                        mismatches.append(
                            f"tool result for {part.tool_name} (call {part.tool_call_id}) answers a call dispatch"
                            " denied, but is not its denial"
                        )
                elif not (part.content == EARLY_STUB and _ends_its_run(messages, index)):
                    mismatches.append(f"tool result for {part.tool_name} (call {part.tool_call_id}) has no dispatch record")
        return mismatches


def _redeemed_mismatch(event: Redeemed, hook: Minted | None) -> list[str]:
    passed = f"the guard passed {event.tool_name} (call {event.tool_call_id})"
    if hook is None:
        return [f"{passed} on a token dispatch never minted"]
    if hook.tool_name != event.tool_name:
        return [f"{passed} on a token dispatch minted for {hook.tool_name}"]
    if (hook.run_id, hook.tool_call_id) != (event.run_id, event.tool_call_id):
        return [f"{passed} on a token dispatch minted for call {hook.tool_call_id} of run {hook.run_id}"]
    return []


def _claim(unclaimed: list[Redeemed], run: Ran) -> Redeemed | None:
    """Take the earliest unclaimed redemption that `run` belongs to, or None."""
    for index, guard in enumerate(unclaimed):
        if run.tool_call_id is not None:
            belongs = (guard.run_id, guard.tool_call_id) == (run.run_id, run.tool_call_id)
        else:
            belongs = guard.tool_name == run.tool_name
        if belongs:
            return unclaimed.pop(index)
    return None


def _ends_its_run(messages: Sequence[ModelMessage], index: int) -> bool:
    """Whether no response of the same run follows `messages[index]`: the SDK ends the run with the
    request that carries its early stubs (`_agent_graph.py:_handle_final_result`)."""
    run_id = messages[index].run_id
    return not any(
        isinstance(later, ModelResponse) and (run_id is None or later.run_id == run_id) for later in messages[index + 1 :]
    )
