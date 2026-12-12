"""A tool whose execution backend this installation lacks is a fact of the installation, not a refused action.

Found on live builds: every call of an EXECUTE tool on an installation with no backend for it was counted as a policy denial
("Execution backend is unavailable."). After three, the run ended at its denial limit, and the person saw only that a limit was
reached. Nothing was refused: there was nothing to run the call on.

Now the call is still answered before anything is prepared, tokenized or run (I14), with its own reason, "not available here",
and the observer records that answer; it does not move the run's denial count, queues no `ToolDenial` and never stops the run.
Attack side: a real policy denial in the same run is still counted and recorded as a denial.
"""

from __future__ import annotations

from test_audit_denials import NOT_AVAILABLE, POLICY, _build, _deps, _error, _found, _identity, _respond, _returns, _spec

from agentogami.contracts import EffectClass, ToolDenial
from agentogami.kernel.dispatch.capability import BACKEND_NOT_AVAILABLE
from agentogami.testing.census import Denied, Minted, Ran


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
    assert deps.tally.denials == 0 and deps.tally.queued_denials() == (), "a missing backend is not a policy denial"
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
    assert deps.tally.queued_denials() == (ToolDenial(run_id="run-1", tool_call_id="call-unlisted", tool="unlisted",
                                                      reason=NOT_AVAILABLE),)


def test_an_execute_tool_outside_the_runs_list_is_still_a_counted_denial_with_no_backend_too() -> None:
    """The missing backend does not hide a call the run may not make: it stays policy's denial, counted and recorded, and the
    run still ends at its denial limit."""
    spec = _spec("run_script", effect=EffectClass.EXECUTE)
    deps = _deps(_identity(), "other", denials=3)
    script = [_respond("run_script"), _respond("run_script"), _respond("run_script"), "done"]
    built = _build(script, {"run_script": _found}, [spec], policy=POLICY)
    built.run(deps)
    assert deps.tally.denials == 3 and deps.stop.reason() == "denials"
    assert [denial.reason for denial in deps.tally.queued_denials()] == [NOT_AVAILABLE] * 3
    assert built.census.of(Minted) == [] and built.census.of(Ran) == []
