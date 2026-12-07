"""H1-04 (review 2026-10-26): the no-progress stop sees repeated identical sandbox calls.

Runtime's path, replayed with the real functions and no database:
- frontier: `progress_call(call, polling=..., execute=...)` (`kernel/runtime/execution.py`), then `progress.decide` and
  `progress.appended` (what `Budget.check_progress` runs on the root-run row);
- dispatch presents an EXECUTE outcome as `ExecResult.model_dump(mode="json")` (`kernel/dispatch/execution.py`), which
  carries the admitted `op_id`, the `journal_ref` and each scratch file's random blob name, all new on every call;
- checkpoint: `ProgressResult(call, ToolReturnPart.model_response_str())` -> `progress.recorded`.

Before the fix `progress_call` never marked a call `execute`, and the cleaning kept the per-call ids, so six identical
`run_in_sandbox` calls with identical output were never stopped (the notice came at the 3rd lap, nothing at the 5th).
The control keeps the receipt's ids fixed: it stops at the 5th lap with or without the fix, so the assertion can pass.
"""

from __future__ import annotations

import pytest
from pydantic_ai.messages import ToolCallPart, ToolReturnPart

from agentogami.contracts import BlobRef, ExecFile, ExecResult
from agentogami.kernel.budget import progress
from agentogami.kernel.budget.progress import ProgressNotice, ProgressResult, ProgressStop
from agentogami.kernel.runtime.execution import progress_call

ARGS = {"task": "task_1", "argv": ["pytest", "-q"]}


def _receipt(n: int, *, fixed_ids: bool) -> dict:
    op = "op_fixed" if fixed_ids else f"op_{n:04d}"
    blob = "blob-fixed" if fixed_ids else f"blob-{n:04d}"
    return ExecResult(
        op_id=op, exit_code=1, stdout_excerpt="1 failed in 0.20s", stderr_excerpt="", truncated=False,
        timed_out=False, journal_ref=f"journal_{op}",
        scratch_files=(ExecFile(path="out.txt", ref=BlobRef(name=blob, sha256="a" * 64, size=3)),),
    ).model_dump(mode="json")


def _replay(*, fixed_ids: bool, execute: bool, tool: str = "run_in_sandbox") -> list[object]:
    history: list[tuple[str, str]] = []
    decisions: list[object] = []
    for n in range(1, 7):
        call = ToolCallPart(tool_name=tool, args=dict(ARGS), tool_call_id=f"c{n}")
        checked = progress_call(call, polling=False, **({"execute": True} if execute else {}))
        assert checked is not None
        decision = progress.decide(history, checked)
        decisions.append(decision)
        if isinstance(decision, ProgressStop):
            break
        history = progress.appended(history, checked)
        part = ToolReturnPart(tool_name=tool, content=_receipt(n, fixed_ids=fixed_ids), tool_call_id=f"c{n}")
        history = progress.recorded(history, [ProgressResult(checked, part.model_response_str())])
    return decisions


def test_control_identical_receipts_stop_at_the_fifth_lap() -> None:
    decisions = _replay(fixed_ids=True, execute=False)
    assert isinstance(decisions[2], ProgressNotice)
    assert isinstance(decisions[4], ProgressStop)


@pytest.mark.parametrize("tool", ["run_in_sandbox", "run_code"])
def test_identical_sandbox_calls_with_identical_output_are_stopped_at_the_fifth_lap(tool: str) -> None:
    """The ids that differ between laps (`op_id`, `journal_ref`, the scratch file's blob name) are not output."""
    decisions = _replay(fixed_ids=False, execute=True, tool=tool)
    kinds = [type(d).__name__ for d in decisions]
    assert isinstance(decisions[2], ProgressNotice), kinds
    assert isinstance(decisions[4], ProgressStop), f"not stopped at the 5th lap: {kinds}"
    assert len(decisions) == 5


def test_a_sandbox_call_whose_output_changes_is_not_stopped() -> None:
    """The ids are dropped, nothing else: a command that fails differently each time is making progress."""
    history: list[tuple[str, str]] = []
    for n in range(1, 8):
        call = ToolCallPart(tool_name="run_in_sandbox", args=dict(ARGS), tool_call_id=f"c{n}")
        checked = progress_call(call, polling=False, execute=True)
        assert checked is not None
        assert not isinstance(progress.decide(history, checked), ProgressStop)
        history = progress.appended(history, checked)
        receipt = _receipt(n, fixed_ids=False)
        receipt["stdout_excerpt"] = f"{n} failed"
        part = ToolReturnPart(tool_name="run_in_sandbox", content=receipt, tool_call_id=f"c{n}")
        history = progress.recorded(history, [ProgressResult(checked, part.model_response_str())])


def test_progress_call_marks_execute_only_when_told() -> None:
    call = ToolCallPart(tool_name="run_in_sandbox", args=dict(ARGS), tool_call_id="c1")
    assert progress_call(call, polling=False).execute is False  # type: ignore[union-attr]
    assert progress_call(call, polling=False, execute=True).execute is True  # type: ignore[union-attr]
