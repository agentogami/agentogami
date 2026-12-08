"""RF-19 review M5 and M7: the plain notes a run that hit a limit carries, and how the code bridge reads its helper's exit.

M5: `limit_note` (kernel/dispatch/execution.py) has three branches (the clock, a killed process, a cut output), each with its own
true text; the killed note names the code the process really ended with (137 from Docker, -9 from a direct kill). M7: the
helper that moves one bridge request (adapters/code_rpc.py `_transfer`) maps its exit deterministically: a helper that ran and
refused untrusted framing (exit 1) is a RuntimeError, so the operation stays unknown (test_run_code.py pins it); exit 137 is
the PID1 reap; any other exit from 125 up, and a hung helper, mean the helper could not run, so polling stops.
"""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from agentogami.adapters import code_rpc
from agentogami.contracts import ExecResult
from agentogami.kernel.dispatch.execution import limit_note


def _result(**changes):
    return ExecResult.model_validate(dict(op_id="op_1", exit_code=0, stdout_excerpt="", stderr_excerpt="", truncated=False,
                                          timed_out=False, scratch_files=(), journal_ref="j_1") | changes)


def test_a_run_inside_its_limits_has_no_note():
    assert limit_note(_result()) is None
    assert limit_note(_result(exit_code=1)) is None


def test_each_limit_has_its_own_true_note():
    assert limit_note(_result(timed_out=True, exit_code=137)) == (
        "The run was stopped at its time limit, so its output is partial. Make the work smaller or faster, or split it "
        "into several runs.")   # a timed-out run is not also called killed, though the clock's kill exits 137
    for code in (137, -9):
        assert limit_note(_result(exit_code=code)) == (
            f"The process was killed by a signal (exit code {code}), most often by the memory limit. Use less memory, for "
            "example read the file in parts.")
    assert limit_note(_result(truncated=True)) == (
        "The output was cut at its size limit. Print less, or write the full result to a file and read the part you need.")
    both = limit_note(_result(timed_out=True, truncated=True))
    assert both.startswith("The run was stopped at its time limit") and both.endswith("read the part you need.")


@pytest.mark.parametrize("code,raised", [(1, RuntimeError), (2, RuntimeError), (124, RuntimeError),
                                         (125, code_rpc._PollUnavailable), (126, code_rpc._PollUnavailable),
                                         (128, code_rpc._PollUnavailable), (136, code_rpc._PollUnavailable),
                                         (137, code_rpc._PollReaped), (138, code_rpc._PollUnavailable),
                                         (255, code_rpc._PollUnavailable)])
def test_the_bridge_helper_exit_code_maps_to_one_outcome(monkeypatch, code, raised):
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, code, b"", b""))
    runner = SimpleNamespace(_docker="docker", _python="python")
    with pytest.raises(raised) as caught:
        code_rpc._transfer(runner, "container")
    assert type(caught.value) is raised   # 137 is the reap itself, never "could not run"; 1 is never a poll stop


def test_a_hung_bridge_helper_stops_polling(monkeypatch):
    def hung(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
    monkeypatch.setattr(subprocess, "run", hung)
    with pytest.raises(code_rpc._PollUnavailable):
        code_rpc._transfer(SimpleNamespace(_docker="docker", _python="python"), "container")
