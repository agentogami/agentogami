"""03.22 I14 trusted host binding through actual composition and SDK admission."""
import pytest
from dataclasses import replace
from pydantic import ValidationError
from execute_harness import BLOCKED, LIMITS, Call, Turn
from execution_backend_harness import ExecutionCase
from runtime_harness import RecordingEmit
from agentogami.contracts import AgentSpec, Conflict, ConflictKind, EventType, SpecRejected
from agentogami.kernel.compose import Composer
from agentogami.kernel.compose.tools import collect_bindings
from agentogami.kernel.dispatch.capability import BACKEND_NOT_AVAILABLE
from agentogami.kernel.policy.evaluation import NOT_IN_RUN
from agentogami.kernel.policy.root import RootScopeBinding

pytestmark = pytest.mark.postgres


class MissingBackend:
    def __init__(self, composer):
        self.composer = composer

    async def assemble(self, spec_ref):
        assembled = await self.composer.assemble(spec_ref)
        # Adversarial host fault after real validation/assembly: the live
        # capability has no backend. No monkeypatch or substitute dispatcher.
        self.composer._entry(assembled.engine).kernel.execution = None
        return assembled


def _denied(case, run_id):
    return [e["payload"] for e in case.rig.events(run_id) if e["type"] == "tool.denied"]


@pytest.mark.law("L7")
def test_i14_missing_runtime_backend_denied_before_prepare_with_audit(runtime_db):
    case = ExecutionCase(runtime_db, "isolated")
    run_id = case.start(assembler=MissingBackend)
    assert case.operations(run_id) == []
    assert case.approvals(run_id) == []
    assert case.backend.calls == [] and case.rig.probe.looked == []
    denied = [e for e in case.rig.events(run_id) if e["type"] == "tool.denied"]
    assert len(denied) == 1 and denied[0]["payload"]["tool"] == "run_script"
    assert not [e for e in case.rig.events(run_id) if e["type"] == "operation.attempt"]


def test_calls_with_no_backend_are_recorded_uncounted_and_hide_no_counted_denial(runtime_db):
    """Each call the installation has no backend for leaves its own `tool.denied`, marked `counted: false`, and moves no count.
    Attack side: such calls around real policy denials neither delay the denial limit nor blur their records."""
    script = lambda key: Call("run_script", {"name": "report"}, id=key)  # noqa: E731
    case = ExecutionCase(runtime_db, "isolated", tools=("runtime_probe_tools",), limits=LIMITS.model_copy(update={"policy_denials": 2}),
        turns=[Turn(calls=(script("s1"),)), Turn(calls=(script("s2"), Call(BLOCKED, {}, id="d1"))), Turn(calls=(script("s3"),)),
               Turn(calls=(Call(BLOCKED, {}, id="d2"),)), Turn(text="never asked")])
    run_id = case.start(assembler=MissingBackend)
    run = case.rig.db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["policy_denials"]) == ("limit_reached", "denials", 2)
    assert len(case.rig.census.requests) == 4, "three uncounted calls did not end the run, the second real denial did"
    unavailable = {"run_id": run_id, "tool": "run_script", "reason": BACKEND_NOT_AVAILABLE, "counted": False}
    refused = {"run_id": run_id, "tool": BLOCKED, "reason": NOT_IN_RUN}
    assert _denied(case, run_id) == [{**unavailable, "tool_call_id": "s1"}, {**unavailable, "tool_call_id": "s2"},
        {**refused, "tool_call_id": "d1"}, {**unavailable, "tool_call_id": "s3"}, {**refused, "tool_call_id": "d2"}]
    assert case.operations(run_id) == [] and case.backend.calls == [] and case.rig.probe.looked == []


def test_an_uncounted_record_commits_with_its_step_and_is_neither_lost_nor_doubled(runtime_db):
    """The checkpoint that writes the record fails just before its commit: the unit rolls back whole, the queue keeps the
    record, and the run's end writes it once."""
    class FailTheFirst(RecordingEmit):
        failed = False

        def __call__(self, uow, draft):
            super().__call__(uow, draft)
            if draft.type is not EventType.TOOL_DENIED or self.failed:
                return
            self.failed = True

            async def fault():
                raise Conflict(ConflictKind.REQUEST_KEY_REUSED, "injected: the checkpoint unit fails after its events")
            uow.before_commit(fault)

    emit = FailTheFirst()
    case = ExecutionCase(runtime_db, "isolated", emit=emit)
    outcome = case.rig.execute(execution=case.binding, authority=case.authority, assembler=MissingBackend)
    assert isinstance(outcome.error, Conflict) and emit.failed
    run_id = outcome.lease.run_id
    run = case.rig.db.run_row(run_id)
    assert (run["status"], run["policy_denials"]) == ("failed", 0)
    [payload] = _denied(case, run_id)
    assert payload["tool"] == "run_script" and payload["counted"] is False


@pytest.mark.parametrize("failure", ["lost", "wrong-op"])
def test_i14_backend_error_or_mismatched_result_is_unknown_without_resend(runtime_db, failure):
    case = ExecutionCase(runtime_db, "isolated", failure=failure)
    run_id = case.start()
    case.approve(run_id)
    case.resume(run_id)
    [operation] = case.operations(run_id)
    assert operation["status"] == "unknown"
    assert operation["effect"] == "execute"
    assert len(case.backend.calls) == 1 and case.backend.lookups == []
    assert case.rig.probe.looked == []
    assert len([e for e in case.rig.events(run_id) if e["type"] == "operation.attempt"]) == 1
    [held] = case.rig.db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert held["status"] == "held" and held["held"] == 19


def test_a_busy_sandbox_is_a_failure_with_no_effect_not_an_unknown_operation(runtime_db):
    """The host refused before it staged, journaled or started anything (admission caps): the model reads a
    bare fact and the operation is a proven non-effect. The same call with any other backend error stays unknown."""
    case = ExecutionCase(runtime_db, "isolated", failure="busy")
    run_id = case.start()
    case.approve(run_id)
    case.resume(run_id)
    [operation] = case.operations(run_id)
    assert operation["status"] == "failed" and operation["effect"] == "execute"
    assert operation["receipt"]["model_result"] == "sandbox busy, retry shortly"
    assert len(case.backend.calls) == 1 and case.backend.lookups == []
    outcome = case.result(run_id)
    assert outcome.unresolved_operations == () and outcome.status.value == "completed"
    [held] = case.rig.db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert held["status"] == "settled" and held["held"] == 0  # the hold is not left open, as it is for an unknown one


def test_a_backend_that_never_started_is_a_failure_with_no_effect_and_the_model_is_told_so(runtime_db):
    """H2-03: a refusal before the launch intent (image not approved, Docker down, authority changed) is a proven
    non-effect, like a busy sandbox, but the model reads that the sandbox could not start, not that it is busy."""
    from agentogami.adapters.execution import ExecutionNotStarted
    case = ExecutionCase(runtime_db, "isolated", failure="not-started")
    run_id = case.start()
    case.approve(run_id)
    case.resume(run_id)
    [operation] = case.operations(run_id)
    assert operation["status"] == "failed" and operation["effect"] == "execute"
    assert operation["receipt"]["model_result"] == ExecutionNotStarted.model_reason
    assert "busy" not in operation["receipt"]["model_result"]
    assert len(case.backend.calls) == 1 and case.backend.lookups == []
    outcome = case.result(run_id)
    assert outcome.unresolved_operations == () and outcome.status.value == "completed"
    [held] = case.rig.db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert held["status"] == "settled" and held["held"] == 0


def test_files_the_sandbox_cannot_take_in_are_a_named_failure_for_the_model_and_the_operator(runtime_db, caplog):
    """Live run par-s2-p14-0202: the backend refused the files past its manifest ceiling on every call, and the model read
    "Try the call again shortly" while the log said only "ValueError". A refusal that repeats on every retry says what is
    wrong (the limit, the files), to the model and in the operator's log; it stays a proven non-effect."""
    import logging
    from agentogami.adapters.execution import ExecutionNotStarted
    case = ExecutionCase(runtime_db, "isolated", failure="over-ceiling")
    run_id = case.start()
    case.approve(run_id)
    with caplog.at_level(logging.WARNING, logger="agentogami.kernel.dispatch.execution"):
        case.resume(run_id)
    [operation] = case.operations(run_id)
    assert operation["status"] == "failed" and operation["effect"] == "execute"
    said = operation["receipt"]["model_result"]
    assert said != ExecutionNotStarted.model_reason and "again shortly" not in said, said
    assert "65,536 bytes" in said and "work/tries/1.json (30,000 bytes)" in said, said
    outcome = case.result(run_id)
    assert outcome.unresolved_operations == () and outcome.status.value == "completed"
    [line] = [r.getMessage() for r in caplog.records if "did not start" in r.getMessage()]
    assert "65,536 bytes" in line and "work/tries/1.json" in line, line


@pytest.mark.parametrize("selection", [None, "os_jail", "vm"], ids=["none-tier", "os-jail", "vm"])
@pytest.mark.law("L7")
def test_i14_none_or_unprovisioned_backend_refuses_without_downgrade(runtime_db, selection):
    """Port NONE/unprovisioned-tier refusal; there is no weaker host fallback."""
    case = ExecutionCase(runtime_db, selection)
    assert any(r.rule == "execute" for r in case.check().refusals)
    with pytest.raises(SpecRejected):
        case.start()
    for table in ("operations", "approvals", "spec_snapshots"):
        assert runtime_db.rows(table, "client_id=:c", {"c": case.rig.client_id}) == []
    assert case.backend.calls == [] and case.rig.probe.looked == []


def test_i14_untrusted_backend_claims_cannot_certify_a_host_callable(runtime_db):
    """Port the old structural no-host-executor guarantee to the kernel boundary."""
    case = ExecutionCase(runtime_db, "isolated")
    raw = case.rig.agent.model_dump(mode="json")
    raw["execution"] = {"backend": "local", "isolated": True}
    with pytest.raises(ValidationError):
        AgentSpec.model_validate(raw)
    case.backend.isolated = True  # a capability hint is not a trusted host binding
    for claim in ("isolated", {"backend": case.backend, "isolated": True}, case.backend):
        with pytest.raises(TypeError, match="trusted host binding"):
            Composer(client_id=case.rig.client_id, deploy=case.rig.deploy, units=None, budget=None,
                     secrets=None, ceiling=None, execution=claim)
    assert case.backend.calls == [] and case.rig.probe.looked == []
    assert runtime_db.rows("operations", "client_id=:c", {"c": case.rig.client_id}) == []
    assert runtime_db.rows("approvals", "client_id=:c", {"c": case.rig.client_id}) == []


@pytest.mark.parametrize("profile,required_rule", [("assist", "execute"), ("act", "write-resource-key")])
def test_i14_host_binding_does_not_remove_profile_or_resource_requirements(runtime_db, profile, required_rule):
    case = ExecutionCase(runtime_db, "isolated")
    # The existing validator probe is EXECUTE/NEVER and has no resource resolver.
    # It was formerly unreachable behind the unconditional no-backend rejection.
    raw = case.rig.agent.model_dump(mode="json")
    raw.update(profile=profile, tools={"modules": ["compose_probe_execute"]}, policy={})
    binding = replace(case.binding, requests={"probe.execute": case.binding.requests["run_script"]})
    report = Composer(client_id=case.rig.client_id, deploy=case.rig.deploy, units=None, budget=None,
                      secrets=None, ceiling=None, execution=binding).validate(AgentSpec.model_validate(raw))
    assert not report.ok
    assert any(r.rule == required_rule for r in report.refusals)
    assert case.backend.calls == [] and case.rig.probe.looked == []


def test_i14_chat_forgery_cannot_reach_the_bound_backend(runtime_db):
    case = ExecutionCase(runtime_db, "isolated")
    case.rig.root_scope = RootScopeBinding(case.rig.agent.policy,
        [b.spec for b in collect_bindings(case.rig.agent.tools.modules)], case.rig.limits, 3600.0)
    first = case.rig.execute(execution=case.binding, authority=case.authority, mode="chat")
    assert first.error is None
    run_id = first.lease.run_id
    assert case.operations(run_id) == case.approvals(run_id) == []
    assert case.backend.calls == [] and case.rig.probe.looked == []
    # W8: run_script is not listed in Chat, so the model is not offered it; the forged call is still refused before any
    # approval, operation or backend (above and below).
    sent = case.rig.census.requests[0].body.decode()
    assert '"name":"run_script"' not in sent.replace(" ", "")
    assert not [e for e in case.rig.events(run_id) if e["type"] == "operation.attempt"]


def test_i14_admission_rechecks_reviewer_before_the_backend(runtime_db):
    case = ExecutionCase(runtime_db, "isolated")
    run_id = case.start()
    case.approve(run_id)
    case.authority.roles = frozenset()  # trusted authority record revoked after the decision
    case.resume(run_id)
    [operation] = case.operations(run_id)
    [approval] = case.approvals(run_id)
    assert operation["status"] == "rejected" and approval["status"] == "approved"
    assert case.backend.calls == [] and case.rig.probe.looked == []
    assert not [e for e in case.rig.events(run_id) if e["type"] == "operation.attempt"]
