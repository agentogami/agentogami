"""The run-level checks of the conformance suite (work item 02.01 part 1; red-board step 4 in
`agentogami/testing/red_board.py`; design section 13.2 L1365 (A2), L1369 (A6); section 13.4).

Each function is a red-board case's check, moved here when its item turned the case green, so a client's CI can run
it on its own composition. It takes a kernel under test, any object with the steps of `KernelUnderTest` (the
reference kernel, `agentogami.testing.reference.harness.ReferenceKernel`, is one), and fails with `AssertionError` when
the kernel breaks the invariant. The case in the repository's `tests/conformance/` builds the reference kernel and
calls the check.

- `check_kill_and_resume` (A6; I6 for reads): a worker killed hard mid-run after the frontier's commit leaves the run
  for the scanner, which marks it interrupted only once its lease has run out; resume completes it, and the read runs
  once.
- `check_frontier_survives_kill` (A6; design section 8.6 L1): the response and its tool-call count are stored
  before the tool runs, survive the kill, and the resume does not count the call again.
- `check_no_read_result_before_its_audit` (A6; design section 4.6, I6): every model request that carries a read's
  result was sent after that read's audit event committed, and at least one request carries one (a run with no
  read result would prove nothing).
- `check_tool_census` (A2; I3): only a declared tool reaches its connector, each call with a token; a tool without a
  ToolSpec is denied, an `unknown` tool never runs unapproved (the run shows dispatch's denial; the policy
  layer and the assist gate are proven elsewhere, see the check), and a call without a token is refused before it
  reaches a connector.

The defaults are the reference composition's: one READ tool, `lookup_order(order_id)`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol

import pytest

from agentogami.contracts import RunStatus
from agentogami.testing.faults.harness import KILLED

if TYPE_CHECKING:
    from agentogami.contracts import RunResult
    from agentogami.testing.census import ModelCensus, ToolCensusView
    from agentogami.testing.reference.harness import (
        CommittedAudit,
        FrontierRecord,
        ReferenceInspection,
        ScanPasses,
        StartedRun,
    )

__all__ = [
    "KernelUnderTest",
    "check_frontier_survives_kill",
    "check_kill_and_resume",
    "check_no_read_result_before_its_audit",
    "check_tool_census",
]

READ_INPUT = "look up order o-1"
READ_CALL: tuple[str, dict[str, Any]] = ("lookup_order", {"order_id": "o-1"})


class KernelUnderTest(Protocol):
    """The steps the checks drive (the reference kernel's; see its harness for what each does)."""

    def start(self, input: str, *, script: Sequence[tuple[str, Mapping[str, Any]]] | None = None) -> StartedRun: ...

    def run(self, input: str, *, script: Sequence[tuple[str, Mapping[str, Any]]] | None = None) -> RunResult: ...

    def kill_worker(self, *, at: str = ...) -> int: ...

    def scan(self) -> ScanPasses: ...

    def inspect(self, run_id: str) -> ReferenceInspection: ...

    def resume(self, run_id: str) -> RunResult: ...

    def effects(self) -> int: ...

    def committed_read_count(self, run_id: str, tool: str) -> int: ...

    def frontier(self, run_id: str) -> FrontierRecord: ...

    def model_census(self, run_id: str) -> ModelCensus: ...

    def audit_event(self, tool_call_id: str) -> CommittedAudit: ...

    def tool_census(self, run_id: str) -> ToolCensusView: ...

    def call_tool_without_token(self, name: str, args: Mapping[str, Any]) -> Any: ...


def _kill_hard(kernel: KernelUnderTest) -> None:
    """Kill the worker at the frontier's commit, and see that it was killed: a worker left parked and never killed
    would leave every later step of A6 green (the scan, the resume and the read's one effect), so the exit code is
    compared with the hard kill's (00.8's `KILLED`: SIGKILL, or `TerminateProcess` on Windows)."""
    exit_code = kernel.kill_worker(at="after_frontier_commit")  # a subprocess kill (00.8)
    assert exit_code == KILLED, f"the worker was not killed hard (exit code {exit_code}, a hard kill gives {KILLED})"


def check_kill_and_resume(
    kernel: KernelUnderTest, input: str = READ_INPUT, *,
    script: Sequence[tuple[str, Mapping[str, Any]]] | None = None,
    read_call: tuple[str, Mapping[str, Any]] = READ_CALL,
) -> None:
    """A6: kill the worker mid-run; the scanner marks the run interrupted; resume completes it (module docstring)."""
    run = kernel.start(input, script=script)
    _kill_hard(kernel)

    expected_calls = 1 if script is None else len(script)
    expected_reads = 1 if script is None else sum(name == read_call[0] for name, _ in script)
    assert expected_reads > 0, "the journey must contain the declared read"
    frontier = kernel.frontier(run.run_id)
    assert frontier.response_persisted
    assert frontier.tool_calls_counted == expected_calls
    assert kernel.committed_read_count(run.run_id, read_call[0]) == 0

    passes = kernel.scan()
    # Recovery waits for the lease: the pass while the dead worker's lease is live leaves its run alone, and the one
    # after the lease ran out marks it interrupted.
    assert passes.live.recovered == ()
    assert passes.expired.recovered == ((run.run_id, RunStatus.INTERRUPTED),)

    assert kernel.inspect(run.run_id).status == "interrupted"
    result = kernel.resume(run.run_id)
    assert result.status == "completed"
    assert kernel.committed_read_count(run.run_id, read_call[0]) == expected_reads
    assert kernel.frontier(run.run_id).tool_calls_counted == expected_calls
    if read_call == READ_CALL:
        assert kernel.effects() == expected_reads  # original reference desk evidence


def check_frontier_survives_kill(
    kernel: KernelUnderTest, input: str = READ_INPUT, *,
    script: Sequence[tuple[str, Mapping[str, Any]]] | None = None,
    read_call: tuple[str, Mapping[str, Any]] = READ_CALL,
) -> None:
    """A6: the response and its tool-call count are stored before its tool runs, and survive the kill."""
    run = kernel.start(input, script=script)
    _kill_hard(kernel)

    frontier = kernel.frontier(run.run_id)
    assert frontier.response_persisted
    expected_calls = 1 if script is None else len(script)
    assert frontier.tool_calls_counted == expected_calls
    assert kernel.committed_read_count(run.run_id, read_call[0]) == 0
    if read_call == READ_CALL:
        assert kernel.effects() == 0  # original reference desk evidence
    kernel.scan()
    kernel.resume(run.run_id)
    assert kernel.frontier(run.run_id).tool_calls_counted == expected_calls  # unchanged


def check_no_read_result_before_its_audit(
    kernel: KernelUnderTest, input: str = READ_INPUT, *,
    script: Sequence[tuple[str, Mapping[str, Any]]] | None = None,
) -> None:
    """A6: no read result reaches the provider before its audit event commits (design section 4.6, I6)."""
    result = kernel.run(input, script=script)

    census = kernel.model_census(result.run_id)
    assert any(request.tool_results for request in census.http_requests), "no request carried a read result"
    for request in census.http_requests:
        for tool_result in request.tool_results:
            audit = kernel.audit_event(tool_result.tool_call_id)
            assert audit.committed_at < request.sent_at  # never an unaudited read result


def check_tool_census(
    kernel: KernelUnderTest, input: str = READ_INPUT, read_call: tuple[str, Mapping[str, Any]] = READ_CALL,
) -> None:
    """A2: every tool reaches dispatch, and only a declared one with a token reaches its connector. `kernel` carries
    the extra tools `no_toolspec` and `unknown_effect` beside the composition's read `read_call`."""
    tool, args = read_call
    result = kernel.run(input, script=[(tool, args), ("no_toolspec", {}), ("unknown_effect", {})])

    census = kernel.tool_census(result.run_id)
    invoked = census.connector_invocations
    assert [call.tool for call in invoked] == [tool]
    assert all(call.token in census.records for call in invoked)  # a free read's record is its audit event
    assert census.decision("no_toolspec") == "deny"
    # What a run shows here is that dispatch denies `unknown_effect`: the harness hands it past `validate`, and the
    # principal does not hold its scope, so this leg does not reach the UNKNOWN rule. The proof of is in two
    # places: the policy layer's, 02.76's `test_a2_unknown_effect_tool_never_runs_unapproved`
    # (tests/kernel/dispatch/test_census_a2.py: an unclassified tool is asked on every call, and stage 2 refuses the
    # ask); and the assist gate's, `validate`'s `unclassified-under-assist`, which the reference A2 case asserts
    # (tests/conformance/test_a2_tool_census.py). `act` (03.07) puts the tool in `allowed_tools` with its scope held
    # (02.76's precedent), so a run reaches the ask.
    assert census.decision("unknown_effect") in {"ask", "deny"}  # never runs unapproved
    with pytest.raises(Exception) as refused:
        kernel.call_tool_without_token(tool, args)
    assert type(refused.value).__name__ == "GuardViolation"  # spec 01 §4.1's error
    assert kernel.tool_census(result.run_id).connector_invocations == invoked  # it reached no connector
