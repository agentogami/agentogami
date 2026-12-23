"""A tool whose execution backend this installation lacks is a fact of the installation, not a refused action.

Found on live builds: every call of an EXECUTE tool on an installation with no backend for it was counted as a policy denial
("Execution backend is unavailable."). After three, the run ended at its denial limit, and the person saw only that a limit was
reached. Nothing was refused: there was nothing to run the call on.

Now the call is still answered before anything is prepared, tokenized or run (I14), with its own reason, "not available here",
and is queued for the run's record as a `ToolDenial` with `counted=False`, which runtime's checkpoint writes as `tool.denied`
(`tests/kernel/runtime/test_execution_backend.py`). It does not move the run's denial count and never stops the run.
Attack side: a real policy denial in the same run is still counted and recorded as a denial, and neither kind of record can
pass for the other.
"""

from __future__ import annotations

import pytest
from test_audit_denials import NOT_AVAILABLE, POLICY, _build, _deps, _error, _found, _identity, _respond, _returns, _spec

from agentogami.contracts import EffectClass, RunTally, ToolDenial
from agentogami.kernel.dispatch.capability import BACKEND_NOT_AVAILABLE
from agentogami.testing.census import Denied, Minted, Ran


def _unavailable(tool_call_id: str) -> ToolDenial:
    return ToolDenial(run_id="run-1", tool_call_id=tool_call_id, tool="run_script", reason=BACKEND_NOT_AVAILABLE, counted=False)


def test_calls_with_no_execution_backend_are_answered_not_available_here_and_never_counted_as_denials() -> None:
    spec = _spec("run_script", effect=EffectClass.EXECUTE)
    deps = _deps(_identity(), "run_script", denials=3)
    script = [_respond("run_script"), _respond("run_script"), _respond("run_script"), _respond("run_script"), "done"]
    built = _build(script, {"run_script": _found}, [spec], policy=POLICY)
    result = built.run(deps)

    assert _returns(result.all_messages())["call-run_script"] == _error(BACKEND_NOT_AVAILABLE)
    assert BACKEND_NOT_AVAILABLE.startswith("Not available here") and "execution backend" in BACKEND_NOT_AVAILABLE
    assert built.census.of(Minted) == [] and built.census.of(Ran) == [], "nothing is prepared or run (I14)"
    denied = built.census.of(Denied)
    assert len(denied) == 4 and {item.reason for item in denied} == {_error(BACKEND_NOT_AVAILABLE)}, denied
    assert deps.tally.denials == 0, "a missing backend is not a policy denial"
    assert deps.tally.queued_denials() == (_unavailable("call-run_script"),) * 4, "each call is queued for the run's record"
    assert not deps.stop.is_set(), "four such calls never reach the run's denial limit of three"
    assert result.output == "done"


def test_a_real_policy_denial_in_the_same_run_is_still_counted_and_recorded() -> None:
    execute = _spec("run_script", effect=EffectClass.EXECUTE)
    other = _spec("unlisted")
    deps = _deps(_identity(), "run_script", denials=3)
    built = _build([_respond("run_script", "unlisted"), "done"], {"run_script": _found, "unlisted": _found},
                   [execute, other], policy=POLICY)
    shown = _returns(built.run(deps).all_messages())

    assert shown["call-run_script"] == _error(BACKEND_NOT_AVAILABLE)
    assert shown["call-unlisted"] == _error(NOT_AVAILABLE)
    assert deps.tally.denials == 1
    refused = ToolDenial(run_id="run-1", tool_call_id="call-unlisted", tool="unlisted", reason=NOT_AVAILABLE)
    assert deps.tally.queued_denials() == (_unavailable("call-run_script"), refused)
    assert refused.counted and "counted" not in refused.model_dump(mode="json"), "a counted denial's payload is what it was"
    assert _unavailable("c").model_dump(mode="json") == {
        "run_id": "run-1", "tool_call_id": "c", "tool": "run_script", "reason": BACKEND_NOT_AVAILABLE, "counted": False}


def test_an_execute_tool_outside_the_runs_list_is_still_a_counted_denial_with_no_backend_too() -> None:
    """The missing backend does not hide a call the run may not make: it stays policy's denial, counted and recorded, and the
    run still ends at its denial limit."""
    spec = _spec("run_script", effect=EffectClass.EXECUTE)
    deps = _deps(_identity(), "other", denials=3)
    script = [_respond("run_script"), _respond("run_script"), _respond("run_script"), "done"]
    built = _build(script, {"run_script": _found}, [spec], policy=POLICY)
    built.run(deps)
    assert deps.tally.denials == 3 and deps.stop.reason() == "denials"
    assert [(denial.reason, denial.counted) for denial in deps.tally.queued_denials()] == [(NOT_AVAILABLE, True)] * 3
    assert built.census.of(Minted) == [] and built.census.of(Ran) == []


def test_a_counted_denial_cannot_be_recorded_as_uncounted_nor_the_reverse() -> None:
    """The two records never mix: a denial that says it was counted always moves the count, and one that says it was not never
    does, so a reader of `tool.denied` can trust `counted`."""
    tally = RunTally(denials=1)
    real = ToolDenial(run_id="run-1", tool_call_id="c", tool="unlisted", reason=NOT_AVAILABLE)
    with pytest.raises(ValueError):
        tally.record_uncounted(real)
    with pytest.raises(ValueError):
        tally.count_denial(_unavailable("c"))
    with pytest.raises(TypeError):
        tally.record_uncounted({"counted": False})  # type: ignore[arg-type]
    assert tally.denials == 1 and tally.queued_denials() == ()
    tally.record_uncounted(_unavailable("c"))
    assert tally.count_denial(real) == 2 and tally.queued_denials() == (_unavailable("c"), real)
