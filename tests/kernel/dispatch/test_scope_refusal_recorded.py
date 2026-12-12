"""A call whose tool needs a permission the person's grant lacks is refused before anything is prepared, and the refusal is
recorded (found on a live run: a token account without the notes permission asked the agent to save a design; the save was
refused while it was being prepared, the model was told only "This call could not be authorized.", and the run's events held
no refusal at all).

Attack: the forbidden call is refused (no preparation callback, no token, nothing runs), the model reads one fixed sentence it
can turn into a true answer for the person (this account is not allowed; ask the account owner or the operator), naming no scope,
role or other account, and the run counts it as a denial whose record names the tool, the class of refusal and the missing
permission by name: the `tool.denied` event's payload (runtime emits each counted denial as one, `test_audit_denials.py`). No
argument and no secret is in the record.
"""

from __future__ import annotations

from typing import Any

from test_audit_denials import (INTERNALS, POLICY, SECRET_SCOPE, _build, _deps, _error, _found, _identity, _respond, _returns,
                                _spec)

from agentogami.contracts import EffectClass, ToolDenial
from agentogami.testing.census import Minted, Ran

NOTES = "workspace.notes"
NOT_PERMITTED = ("This account is not allowed to use this tool. "
                 "Ask the account owner or the operator for access if it is needed.")


def test_a_write_the_grant_lacks_a_scope_for_is_refused_before_preparation_and_recorded_with_the_missing_scope() -> None:
    prepared: list[Any] = []

    def resolve(args: Any, context: Any) -> str:
        prepared.append(args)   # the host's own preparation (it would refuse too, with no record)
        raise RuntimeError("workspace notes require current owner authority")

    spec = _spec("save_design", effect=EffectClass.WRITE_IDEMPOTENT, scopes=[NOTES, "crm.read"], resolve_resource=resolve)
    deps = _deps(_identity(), "save_design")
    built = _build([_respond("save_design"), "done"], {"save_design": _found}, [spec], policy=POLICY)
    shown = _returns(built.run(deps).all_messages())["call-save_design"]

    assert shown == _error(NOT_PERMITTED)
    assert NOTES not in shown and not [internal for internal in INTERNALS if internal in shown]
    assert prepared == [], "nothing is prepared for a call the grant does not allow"
    assert built.census.of(Minted) == [] and not [ran for ran in built.census.of(Ran) if ran.tool_name == "save_design"]
    assert deps.tally.denials == 1
    [denial] = deps.tally.queued_denials()
    assert denial == ToolDenial(run_id="run-1", tool_call_id="call-save_design", tool="save_design", reason=NOT_PERMITTED,
                                kind="missing_scope", missing_scopes=(NOTES,))
    # the `tool.denied` payload as runtime's checkpoint emits it (`_emit_denials`: the denial in JSON mode)
    assert denial.model_dump(mode="json") == {"run_id": "run-1", "tool_call_id": "call-save_design", "tool": "save_design",
                                              "reason": NOT_PERMITTED, "kind": "missing_scope", "missing_scopes": [NOTES]}


def test_a_read_the_grant_lacks_a_scope_for_is_recorded_the_same_way() -> None:
    spec = _spec("ledger", scopes=[SECRET_SCOPE])
    deps = _deps(_identity(), "ledger")
    built = _build([_respond("ledger"), "done"], {"ledger": _found}, [spec], policy=POLICY)
    shown = _returns(built.run(deps).all_messages())["call-ledger"]
    assert shown == _error(NOT_PERMITTED) and SECRET_SCOPE not in shown
    [denial] = deps.tally.queued_denials()
    assert (denial.kind, denial.missing_scopes) == ("missing_scope", (SECRET_SCOPE,))


def test_other_denials_keep_their_record_with_no_class_or_scope() -> None:
    spec = _spec("unlisted")
    deps = _deps(_identity(), "other")
    built = _build([_respond("unlisted"), "done"], {"unlisted": _found}, [spec], policy=POLICY)
    built.run(deps)
    [denial] = deps.tally.queued_denials()
    assert (denial.kind, denial.missing_scopes) == (None, ())
    assert "kind" not in ToolDenial(run_id="r", tool_call_id="c", tool="t", reason="x").model_dump(mode="json", exclude_defaults=True)
