"""03.06 admission: actual SDK resumed calls, real transactions and committed evidence."""

from __future__ import annotations

import httpx
import pytest
import asyncio
from dataclasses import replace
from sqlalchemy import select, update

from agentogami.contracts import ApprovalStatus, StateUnavailable, ToolCost, ToolOutcome, GuardViolation
from agentogami.kernel.compose import Composer
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import SqlUnitOfWork, tables
from execute_harness import Call, Rig, Turn, spec
from runtime_harness import RuntimeDb
from test_runtime_approval_resume import decide
from agentogami.contracts import AgentSpec
from agentogami.contracts import Principal
from agentogami.hosts.requirements import act_requirements
from agentogami.testing.lost_response import ToolLostResponseFixture
from agentogami.testing.reference.writes import DESTINATION, bind
import ask_probe_tools  # noqa: F401

pytestmark = pytest.mark.postgres


class Authority:
    def __init__(self, rig):
        self.rig = rig
        self.missing = False
        self.scopes = None
        self.roles = frozenset({"supervisor"})

    async def current(self, client_id, tenant_id, subject_id):
        if self.missing:
            return None
        principal = self.rig.principal()
        if (client_id, tenant_id) != (principal.client_id, principal.tenant_id):
            return None
        if subject_id == principal.subject_id:
            if self.scopes is not None:
                principal = principal.model_copy(update={"scopes": self.scopes})
            return CurrentIdentity(principal, frozenset())
        if subject_id == "reviewer":
            return CurrentIdentity(principal.model_copy(update={"subject_id": subject_id}), self.roles)
        return None


def write_fixture(declaration, callback, args, resource_key, payload):
    """Declare reviewed inputs for the original callback's existing transport seam."""
    return ToolLostResponseFixture(declaration, callback, args, resource_key, payload, bind,
        Principal(client_id="fixture", tenant_id="t1", subject_id="u1", kind="user", scopes={"tools.write"}),
        Principal(client_id="fixture", tenant_id="t1", subject_id="reviewer-1", kind="user", scopes=set()))


def write_rig(db, monkeypatch, *, body=None, paid=False, calls=1):
    binding = ask_probe_tools.write
    if body is not None:
        binding = binding.model_copy(update={"fn": body, "fixtures": (
            write_fixture(binding.spec, body, {"key": "0"}, "probe:0", {"key": "0"}),)})
    if paid:
        declaration = binding.spec.model_copy(update={"cost": ToolCost(per_call=19)})
        # Only the cost changes: retain each reviewed transport/input witness.
        binding = binding.model_copy(update={"spec": declaration, "fixtures": tuple(
            replace(fixture, spec=declaration) for fixture in binding.fixtures)})
    if body is not None or paid:
        monkeypatch.setattr(ask_probe_tools, "write", binding)
    raw = spec(tools=("ask_probe_tools",), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {"probe.write": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    rig = Rig(db, [Turn(calls=tuple(Call("probe.write", {"key": str(n)}) for n in range(calls))), Turn(text="done")],
              allowed_tools=frozenset({"probe.write"}), scopes=frozenset({"tools.write"}),
              agent=AgentSpec.model_validate(raw))
    return rig, authorize_rig(rig, monkeypatch)


def authorize_rig(rig, monkeypatch):
    authority = Authority(rig)
    original = Composer.__init__

    def wired(self, **kwargs):
        kwargs.setdefault("act_requirements", act_requirements())
        original(self, **kwargs)
        self._authority = authority
    monkeypatch.setattr(Composer, "__init__", wired)
    return authority


def resume(rig, run_id, before_execute=None):
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("admission-worker", 1)
            if before_execute is not None:
                await before_execute(engine, lease)
            await runtime.execute(lease)
    rig.db.run(go)


@pytest.mark.parametrize("effect,kinds,status", [
    ("WRITE_IDEMPOTENT", ("send", "send"), "succeeded"),
    ("WRITE_RECONCILABLE", ("send", "lookup"), "succeeded"),
    ("WRITE_UNSAFE", ("send",), "unknown"),
])
def test_paid_runtime_variant_fixture_uses_original_callback_after_reply_loss(
    runtime_db, pg_schema, monkeypatch, effect, kinds, status,
):
    from agentogami.contracts import EffectClass
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing.reference import writes
    from agentogami.testing.fakes import FakeConnector

    destination = FakeConnector(effect)
    invoked = []

    async def original_callback(action, context):
        invoked.append(action.idempotency_key)
        transport = DESTINATION.get() if DESTINATION.get() is not None else destination
        receipt = await transport.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result="saved")

    async def original_lookup(key, context):
        if DESTINATION.get() is not None:
            return await writes.lookup(key, context)
        from agentogami.testing.connector_fixtures import lookup_by_ref
        return await lookup_by_ref(destination.lookup_outcome, key, absent_is_final=True)

    declaration = ask_probe_tools.write.spec.model_copy(update={
        "effect": EffectClass[effect], "cost": ToolCost(per_call=1),
        "idempotency_window_s": 3600 if effect == "WRITE_IDEMPOTENT" else None,
        "lookup_outcome": original_lookup if effect == "WRITE_RECONCILABLE" else None})
    fixture = write_fixture(declaration, original_callback, {"key": "0"}, "probe:0", {"key": "0"})
    with monkeypatch.context() as constructor:
        constructor.setattr(ask_probe_tools, "write", ask_probe_tools.write.model_copy(update={
            "spec": declaration, "fn": original_callback, "fixtures": (fixture,)}))
        write_rig(runtime_db, constructor, paid=True)
        paid = ask_probe_tools.write
    monkeypatch.setattr(ask_probe_tools, "write", paid)
    [paid_fixture] = paid.fixtures
    assert paid_fixture.spec.cost == ToolCost(per_call=19)
    assert paid_fixture.callback is original_callback and paid_fixture.bind is fixture.bind
    assert (paid_fixture.args, paid_fixture.resource_key, paid_fixture.payload) == (
        {"key": "0"}, "probe:0", {"key": "0"})

    client = writes.fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = ["ask_probe_tools"]
    raw["policy"]["approvals"] = {"probe.write": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    deployment = client.deploy.model_dump(mode="json")
    deployment["identity"]["tokens"][0]["scopes"] = ["tools.write"]
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deployment))
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        [checked] = registered_fixtures(composition)
        assert checked is paid_fixture
        proof = lost_response(composition, pg_schema, checked)
    assert checked_evidence(proof) and proof.calls == kinds and proof.effects == 1 and proof.status == status
    assert len(invoked) == kinds.count("send") and len(set(invoked)) == 1
    assert not destination.calls, "certification must bind the original callback's transport"


@pytest.mark.parametrize("failure", [None, "authority", "before_commit"])
def test_admission_checks_roll_back_and_fail_closed(runtime_db: RuntimeDb, monkeypatch, failure):
    rig, authority = write_rig(runtime_db, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    authority.missing = failure == "authority"
    original = SqlUnitOfWork.__aexit__
    seen = []

    async def end(uow, kind, error, tb):
        if kind is None:
            admitted = (await uow.session.execute(select(tables.operations.c.op_id).where(
                tables.operations.c.run_id == run_id, tables.operations.c.status == "admitted"))).first()
            if admitted:
                seen.append(admitted[0])
                if failure == "before_commit":
                    error = RuntimeError("admission transaction failed before COMMIT")
                    await original(uow, type(error), error, error.__traceback__)
                    raise error
        return await original(uow, kind, error, tb)
    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)
    if failure == "before_commit":
        with pytest.raises(RuntimeError, match="admission transaction failed"):
            resume(rig, run_id)
    else:
        resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id = :r", {"r": run_id})
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    if failure is None:
        assert seen and operation["status"] == "succeeded"
        assert approval["status"] == "consumed"
        assert rig.probe.looked == [("toolu_0_0", "WRITE EFFECT")]
    else:
        assert operation["status"] == "rejected"
        assert approval["status"] == "approved"
        assert rig.probe.looked == []
        assert not [e for e in rig.events(run_id) if e["type"] == "operation.attempt"]


def test_lost_commit_ack_recovered_not_rejected(runtime_db: RuntimeDb, monkeypatch):
    rig, _ = write_rig(runtime_db, monkeypatch, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = SqlUnitOfWork.__aexit__
    lost = []

    async def end(uow, kind, error, tb):
        admitted = None
        if kind is None and not lost:
            admitted = (await uow.session.execute(select(tables.operations.c.op_id).where(
                tables.operations.c.run_id == run_id, tables.operations.c.status == "admitted"))).first()
        result = await original(uow, kind, error, tb)
        if admitted:
            lost.append(admitted[0])
            raise StateUnavailable(commit_unknown=True)
        return result
    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)
    with pytest.raises(StateUnavailable) as refused:
        resume(rig, run_id)
    assert refused.value.commit_unknown and len(lost) == 1
    [operation] = runtime_db.rows("operations", "run_id = :r", {"r": run_id})
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert operation["status"] == "admitted" and approval["status"] == "consumed"
    [reservation] = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert reservation["status"] == "held" and reservation["held"] == 19
    assert rig.probe.looked == []
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 1


@pytest.mark.parametrize("change", ["required_scope", "unrelated_scope", "reviewer_role"])
def test_admission_rechecks_operation_specific_current_authority(runtime_db, monkeypatch, change):
    rig, authority = write_rig(runtime_db, monkeypatch)
    rig.scopes = frozenset({"tools.write", "unrelated.read"})
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    if change == "reviewer_role":
        authority.roles = frozenset({"equal_scopes_wrong_role"})
    else:
        authority.scopes = frozenset({"tools.write"} if change == "unrelated_scope" else {"unrelated.read"})
    resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id = :r", {"r": run_id})
    assert operation["status"] == ("succeeded" if change == "unrelated_scope" else "rejected")
    assert len(rig.probe.looked) == (1 if change == "unrelated_scope" else 0)


@pytest.mark.parametrize("fault", ["fence", "frontier", "frontier_args", "policy", "approval", "budget", "intent"])
def test_admission_seven_check_failure_matrix(runtime_db, monkeypatch, fault):
    from agentogami.kernel.dispatch import admission
    rig, _ = write_rig(runtime_db, monkeypatch, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = admission.Admission._transaction

    async def attack(service, deps, prepared, tool, wait, check_live):
        async with service.units(scope_of(deps.identity.principal)) as uow:
            if fault == "fence":
                await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(cancel_requested=True))
            if fault == "frontier":
                await uow.session.execute(update(tables.message_tool_calls).where(tables.message_tool_calls.c.run_id == run_id).values(tool_name="forged.tool"))
            if fault == "frontier_args":
                # The persisted response is insert-only. Attack the submitted action
                # after resume validation; admission must compare it with that response.
                prepared = prepared.model_copy(update={"args": {"key": "changed-after-resume-validation"}})
            if fault == "approval":
                await uow.session.execute(update(tables.approvals).where(tables.approvals.c.run_id == run_id).values(digest="0" * 64))
            if fault == "budget":
                await uow.session.execute(update(tables.budget_scopes).where(tables.budget_scopes.c.key == run_id).values(allowance=0))
        return await original(service, deps, prepared, tool, wait, check_live)
    monkeypatch.setattr(admission.Admission, "_transaction", attack)
    if fault == "policy":
        def raised(*args, **kwargs):
            raise RuntimeError("policy callback failed")
        monkeypatch.setattr(admission, "_evaluate", raised)
    if fault == "intent":
        original_emit = admission.emit
        def interrupted(uow, draft):
            original_emit(uow, draft)
            if draft.type.value == "operation.attempt":
                raise RuntimeError("intent event failure")
        monkeypatch.setattr(admission, "emit", interrupted)
    if fault.startswith("frontier"):
        with pytest.raises(GuardViolation, match="stored frontier"):
            resume(rig, run_id)
    elif fault == "intent":
        with pytest.raises(RuntimeError, match="intent event failure"):
            resume(rig, run_id)
    else:
        resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id = :r", {"r": run_id})
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert operation["status"] == "rejected" and approval["status"] == "approved"
    assert rig.probe.looked == []
    assert not runtime_db.rows("reservations", "run_id = :r AND purpose = 'tool'", {"r": run_id})
    assert not [e for e in rig.events(run_id) if e["type"] == "operation.attempt"]


@pytest.mark.parametrize("authorized", [True, False])
def test_policy_allowed_write_uses_domain_key_only_after_current_checks(runtime_db, monkeypatch, authorized):
    from agentogami.contracts import ApprovalNever
    from agentogami.kernel.dispatch.capability import authorized_action
    calls = []

    def domain(args):
        assert authorized_action() is None
        calls.append("domain")
        return "domain:" + args.key

    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        assert action.approval_id is None
        assert action.idempotency_key == "domain:0"
        calls.append("body")
        return ToolOutcome.success(model_result="saved")
    rig, authority = write_rig(runtime_db, monkeypatch, body=body)
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"approval": ApprovalNever(), "domain_key": domain})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": declaration,
        "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    raw = rig.agent.model_dump(mode="json")
    raw["policy"]["approvals"] = {}
    rig.agent = AgentSpec.model_validate(raw)
    authority.missing = not authorized
    result = rig.execute()
    assert result.error is None
    run_id = result.lease.run_id
    operations = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert calls == (["domain", "body"] if authorized else [])
    assert not runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    if authorized:
        assert len(operations) == 1 and operations[0]["status"] == "succeeded"
    else:
        assert operations == []
        [event] = [event for event in rig.events(run_id) if event["type"] == "operation.rejected"]
        assert event["op_id"] is None


@pytest.mark.parametrize("refusal", ["missing_reviewers", "paused"])
def test_new_write_policy_denial_never_enters_durable_admission(runtime_db, monkeypatch, refusal):
    """A real policy Deny precedes admission; it grants no durable authority or effect."""
    from agentogami.kernel.dispatch.admission import Admission
    from agentogami.testing.census import Denied, Minted, ToolCensus
    from pydantic_ai.messages import ModelRequest, ToolReturnPart

    rig, _ = write_rig(runtime_db, monkeypatch, paid=True)
    raw = rig.agent.model_dump(mode="json")
    if refusal == "missing_reviewers":
        # `validate` now refuses this spec; the runtime's own fail-closed denial is what this case pins.
        from agentogami.kernel.compose import validation
        monkeypatch.setattr(validation, "_RULES", tuple(r for r in validation._RULES if r[0] != "write-without-reviewer"))
        raw["policy"]["approvals"] = {}
        expected = "This call needs an approval, which this assistant cannot ask for."
    else:
        raw["policy"]["controls"] = [{"mode": "read_only", "tool": "probe.write"}]
        expected = "This call is paused by policy."
    rig.agent = AgentSpec.model_validate(raw)
    census = ToolCensus()
    rig.observer = census
    entered = []
    original = Admission.admit

    async def record(service, *args, **kwargs):
        entered.append(args[1].tool)
        return await original(service, *args, **kwargs)

    monkeypatch.setattr(Admission, "admit", record)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    assert entered == []
    assert rig.probe.looked == [] and census.of(Minted) == []
    [denied] = census.of(Denied)
    assert denied.reason == '{"error": "' + expected + '"}'
    [result] = [part for message in rig.stored(run_id) if isinstance(message, ModelRequest)
                for part in message.parts if isinstance(part, ToolReturnPart)]
    assert result.content == denied.reason
    for table in ("operations", "approvals"):
        assert runtime_db.rows(table, "run_id=:r", {"r": run_id}) == []
    assert runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id}) == []
    assert not [e for e in rig.events(run_id) if e["type"].startswith("operation.")]
    assert len([e for e in rig.events(run_id) if e["type"] == "tool.denied"]) == (
        0 if refusal == "missing_reviewers" else 1)


def test_attempt_and_consumption_commit_before_body_and_settlement_before_present(runtime_db, monkeypatch):
    from execute_harness import committed
    from agentogami.kernel.dispatch import KernelToolCapability
    seen = []

    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="delivered")
        rows = await committed(context.deps.engine,
            "SELECT o.status, a.status AS approval, r.status AS reservation FROM operations o "
            "JOIN approvals a ON a.approval_id=o.approval_id JOIN reservations r ON r.attempt_id=:a WHERE o.op_id=:o",
            {"a": action.reservation_id, "o": action.prepared.op_id})
        assert rows == [{"status": "admitted", "approval": "consumed", "reservation": "held"}]
        events = await committed(context.deps.engine, "SELECT type FROM outbox_events WHERE op_id=:o AND type='operation.attempt'",
                                 {"o": action.prepared.op_id})
        assert len(events) == 1
        seen.append("body")
        return ToolOutcome.success(receipt={"destination_id": "receipt-one"}, model_result="delivered")
    rig, _ = write_rig(runtime_db, monkeypatch, body=body, paid=True)
    original = KernelToolCapability._present

    async def present(capability, deps, call_id, result, limit):
        if result == "delivered":
            rows = await committed(rig.probe.engine, "SELECT status FROM operations WHERE run_id=:r", {"r": deps.identity.run_id})
            assert rows == [{"status": "succeeded"}]
            rows = await committed(rig.probe.engine, "SELECT status, actual FROM reservations WHERE run_id=:r AND purpose='tool'", {"r": deps.identity.run_id})
            assert rows == [{"status": "settled", "actual": 19}]
            seen.append("present")
        return await original(capability, deps, call_id, result, limit)
    monkeypatch.setattr(KernelToolCapability, "_present", present)
    first = rig.execute()
    assert first.error is None
    decide(rig, first.lease.run_id, ApprovalStatus.APPROVED)
    resume(rig, first.lease.run_id)
    assert seen == ["body", "present"]


def test_duplicate_admission_consumes_once_and_only_winner_invokes(runtime_db, monkeypatch):
    from agentogami.kernel.dispatch.admission import Admission, AdmittedAction
    from agentogami.kernel.policy.consume import PolicyRefusal
    rig, _ = write_rig(runtime_db, monkeypatch, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = Admission.admit
    results = []

    async def race(service, *args):
        outcomes = await asyncio.gather(original(service, *args), original(service, *args), return_exceptions=True)
        results.extend(outcomes)
        winners = [value for value in outcomes if isinstance(value, AdmittedAction)]
        assert len(winners) == 1
        return winners[0]
    monkeypatch.setattr(Admission, "admit", race)
    resume(rig, run_id)
    assert len([value for value in results if isinstance(value, PolicyRefusal)]) == 1
    assert len(rig.probe.looked) == 1
    assert len(runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})) == 1
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 1


@pytest.mark.parametrize("stop_after_queue", [True, False])
def test_queued_paid_write_rechecks_shared_denial_stop_before_admission(runtime_db, monkeypatch, stop_after_queue):
    from agentogami.contracts import Deny
    from agentogami.kernel.dispatch import admission, KernelToolCapability

    rig, _ = write_rig(runtime_db, monkeypatch, calls=2, paid=True)
    rig.limits = rig.limits.model_copy(update={"policy_denials": 1})
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    real_lock = admission.Admission.lock
    real_transaction = admission.Admission._transaction
    real_evaluate = admission._evaluate
    real_durable = KernelToolCapability._durable
    entered = queued = shared_stop = None
    acquired = []

    class ObservedLock:
        def __init__(self, lock):
            self.lock = lock

        async def __aenter__(self):
            if self.lock.locked():
                queued.set()
            await self.lock.acquire()
            acquired.append(None if shared_stop is None else shared_stop.reason())

        async def __aexit__(self, *error):
            self.lock.release()

    def lock(service, target_run):
        return ObservedLock(real_lock(service, target_run))

    async def transaction(service, deps, prepared, tool, wait, check_live):
        nonlocal shared_stop
        shared_stop = deps.stop
        if prepared.args["key"] == "0":
            entered.set()
            await asyncio.wait_for(queued.wait(), timeout=5)
        return await real_transaction(service, deps, prepared, tool, wait, check_live)

    async def durable(capability, ctx, call, *args):
        if call.tool_call_id == "toolu_0_1":
            await asyncio.wait_for(entered.wait(), timeout=5)
        return await real_durable(capability, ctx, call, *args)

    def evaluate(identity, prepared, **kwargs):
        if stop_after_queue and prepared.args["key"] == "0":
            return Deny(reason="current policy refuses first action")
        return real_evaluate(identity, prepared, **kwargs)

    async def before(engine, lease):
        nonlocal entered, queued
        entered, queued = asyncio.Event(), asyncio.Event()

    monkeypatch.setattr(KernelToolCapability, "_durable", durable)
    monkeypatch.setattr(admission.Admission, "lock", lock)
    monkeypatch.setattr(admission.Admission, "_transaction", transaction)
    monkeypatch.setattr(admission, "_evaluate", evaluate)
    resume(rig, run_id, before)
    assert acquired == [None, "denials" if stop_after_queue else None]
    operations = runtime_db.rows("operations", "run_id=:r ORDER BY tool_call_id", {"r": run_id})
    approvals = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    reservations = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    attempts = [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    if stop_after_queue:
        assert rig.probe.looked == [], "a queued write executed after RunStop(denials)"
        assert [operation["status"] for operation in operations] == ["rejected", "rejected"]
        assert [approval["status"] for approval in approvals] == ["approved", "approved"]
        assert reservations == []
        assert attempts == []
        assert rig.result(run_id).limit_reason.value == "denials"
    else:
        assert rig.probe.looked == [("toolu_0_0", "WRITE EFFECT"), ("toolu_0_1", "WRITE EFFECT")]
        assert [operation["status"] for operation in operations] == ["succeeded", "succeeded"]
        assert [approval["status"] for approval in approvals] == ["consumed", "consumed"]
        assert len(reservations) == len(attempts) == 2
        assert all(reservation["status"] == "settled" for reservation in reservations)


@pytest.mark.parametrize("refusal", ["denials", "ledger", None])
def test_admission_resource_retry_rechecks_live_stop_and_sticky_refusal(runtime_db, monkeypatch, refusal):
    from agentogami.kernel.dispatch import admission, KernelToolCapability

    rig, _ = write_rig(runtime_db, monkeypatch, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    real_durable = KernelToolCapability._durable
    real_transaction = admission.Admission._transaction
    kernel = context_run_id = None
    transactions = []

    async def durable(capability, ctx, *args):
        nonlocal kernel, context_run_id
        kernel, context_run_id = capability, ctx.run_id
        return await real_durable(capability, ctx, *args)

    async def transaction(service, deps, *args):
        transactions.append(deps.stop.reason())
        if len(transactions) == 1:
            if refusal == "denials":
                deps.stop.set("denials")
            elif refusal == "ledger":
                kernel.ledger.refuse(context_run_id, GuardViolation("sticky refusal during resource wait"))
            raise admission.ResourceBusy("resource holder is still admitted")
        return await real_transaction(service, deps, *args)

    monkeypatch.setattr(KernelToolCapability, "_durable", durable)
    monkeypatch.setattr(admission.Admission, "_transaction", transaction)
    if refusal == "ledger":
        with pytest.raises(GuardViolation, match="sticky refusal during resource wait"):
            resume(rig, run_id)
    else:
        resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    reservations = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    attempts = [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    if refusal is not None:
        assert approval["status"] == "approved", "retry consumed approval after a live refusal"
        assert operation["status"] == "rejected"
        assert reservations == attempts == rig.probe.looked == []
        assert transactions == [None], "refused retry must not start another admission transaction"
    else:
        assert transactions == [None, None]
        assert operation["status"] == "succeeded" and approval["status"] == "consumed"
        assert len(reservations) == len(attempts) == len(rig.probe.looked) == 1


@pytest.mark.parametrize("when", ["authority", "intent", "after_commit"])
def test_live_stop_rolls_back_waiting_admission_but_preserves_committed_call(runtime_db, monkeypatch, when):
    from agentogami.kernel.dispatch import admission, KernelToolCapability

    rig, _ = write_rig(runtime_db, monkeypatch, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    real_durable = KernelToolCapability._durable
    real_requester = admission.current_requester
    real_transition = admission.transition_operation
    real_admit = admission.Admission.admit
    shared_stop = None

    async def durable(capability, ctx, *args):
        nonlocal shared_stop
        shared_stop = ctx.deps.stop
        return await real_durable(capability, ctx, *args)

    async def requester(*args):
        result = await real_requester(*args)
        if when == "authority":
            shared_stop.set("denials")
        return result

    async def transition(*args, **kwargs):
        result = await real_transition(*args, **kwargs)
        if when == "intent" and kwargs.get("status") == "admitted":
            shared_stop.set("denials")
        return result

    async def admit(service, *args):
        result = await real_admit(service, *args)
        if when == "after_commit":
            shared_stop.set("denials")
        return result

    monkeypatch.setattr(KernelToolCapability, "_durable", durable)
    monkeypatch.setattr(admission, "current_requester", requester)
    monkeypatch.setattr(admission, "transition_operation", transition)
    monkeypatch.setattr(admission.Admission, "admit", admit)
    resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    reservations = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    attempts = [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    assert rig.result(run_id).limit_reason.value == "denials"
    if when == "after_commit":
        assert operation["status"] == "succeeded" and approval["status"] == "consumed"
        assert len(reservations) == len(attempts) == len(rig.probe.looked) == 1
        assert reservations[0]["status"] == "settled"
    else:
        assert operation["status"] == "rejected" and approval["status"] == "approved"
        assert reservations == attempts == rig.probe.looked == []


def test_same_run_write_lock_covers_body_until_outcome_commit(runtime_db, monkeypatch):
    from agentogami.kernel.dispatch import KernelToolCapability
    from execute_harness import committed
    entered = None
    second = None
    observations = []
    original = KernelToolCapability._durable

    async def announced(capability, ctx, call, *args):
        if call.tool_call_id == "toolu_0_1":
            await asyncio.wait_for(entered.wait(), timeout=5)
            second.set()
        return await original(capability, ctx, call, *args)
    monkeypatch.setattr(KernelToolCapability, "_durable", announced)

    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        if action.prepared.args["key"] == "0":
            entered.set()
            await asyncio.wait_for(second.wait(), timeout=5)
            rows = await committed(context.deps.engine, "SELECT status FROM operations WHERE run_id=:r ORDER BY tool_call_id",
                                   {"r": action.prepared.call_key[0]})
            assert rows == [{"status": "admitted"}, {"status": "awaiting_approval"}]
        else:
            rows = await committed(context.deps.engine, "SELECT status FROM operations WHERE run_id=:r AND tool_call_id='toolu_0_0'",
                                   {"r": action.prepared.call_key[0]})
            assert rows == [{"status": "succeeded"}]
        observations.append(action.prepared.args["key"])
        return ToolOutcome.success(model_result="saved")
    rig, _ = write_rig(runtime_db, monkeypatch, body=body, calls=2)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)

    async def before(engine, lease):
        nonlocal entered, second
        entered, second = asyncio.Event(), asyncio.Event()
    resume(rig, run_id, before)
    assert observations == ["0", "1"]


@pytest.mark.parametrize("point", ["body_error", "timeout", "outcome_rollback", "outcome_lost_ack", "presentation"])
def test_write_uncertainty_and_outcome_commit_boundaries(runtime_db, monkeypatch, point):
    from agentogami.kernel.dispatch import KernelToolCapability
    effects = []

    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="secret-result-marker")
        effects.append(action.prepared.op_id)
        if point == "body_error":
            raise RuntimeError("destination response lost")
        if point == "timeout":
            await asyncio.Event().wait()
        return ToolOutcome.success(receipt={"id": "effect"}, model_result="secret-result-marker")
    rig, _ = write_rig(runtime_db, monkeypatch, body=body, paid=True)
    if point == "timeout":
        binding = ask_probe_tools.write
        declaration = binding.spec.model_copy(update={"timeout_s": 0.03})
        monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": declaration,
            "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    if point.startswith("outcome"):
        original = SqlUnitOfWork.__aexit__
        failed = []
        async def end(uow, kind, error, tb):
            found = None
            if kind is None and not failed:
                found = (await uow.session.execute(select(tables.operations.c.op_id).where(
                    tables.operations.c.run_id == run_id, tables.operations.c.status == "succeeded"))).first()
            if found:
                failed.append(found[0])
                if point == "outcome_rollback":
                    error = StateUnavailable(commit_unknown=False)
                    await original(uow, type(error), error, error.__traceback__)
                    raise error
            result = await original(uow, kind, error, tb)
            if found:
                raise StateUnavailable(commit_unknown=True)
            return result
        monkeypatch.setattr(SqlUnitOfWork, "__aexit__", end)
    if point == "presentation":
        original_present = KernelToolCapability._present
        async def presentation(capability, deps, call_id, result, limit):
            if result == "secret-result-marker":
                raise RuntimeError("presentation failed")
            return await original_present(capability, deps, call_id, result, limit)
        monkeypatch.setattr(KernelToolCapability, "_present", presentation)
    if point.startswith("outcome"):
        with pytest.raises(StateUnavailable):
            resume(rig, run_id)
    elif point == "presentation":
        with pytest.raises(RuntimeError, match="presentation failed"):
            resume(rig, run_id)
    else:
        resume(rig, run_id)
    assert len(effects) == 1
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    [reservation] = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    expected = "unknown" if point in {"body_error", "timeout"} else "admitted" if point == "outcome_rollback" else "succeeded"
    assert op["status"] == expected
    assert reservation["status"] == ("held" if expected in {"admitted", "unknown"} else "settled")
    if point.startswith("outcome") or point == "presentation":
        assert len(rig.census.requests) == 1
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.outcome"]) == (0 if point == "outcome_rollback" else 1)


def test_nested_write_frontier_refusal_cannot_be_swallowed(runtime_db, monkeypatch):
    from agentogami.kernel.dispatch import KernelToolCapability
    from pydantic_ai.messages import ToolCallPart
    rig, _ = write_rig(runtime_db, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = KernelToolCapability.wrap_tool_execute
    caught = []

    async def attack(capability, ctx, **kwargs):
        if ctx.tool_call_approved and ctx.tool_call_id == "toolu_0_0":
            async def swallowed(args):
                try:
                    await asyncio.wait_for(ctx.tool_manager.handle_call(
                        ToolCallPart("probe.write", {"key": "nested"}, tool_call_id="nested-write")), timeout=3)
                except GuardViolation as error:
                    caught.append(str(error))
                return ToolOutcome.success(model_result="inner hook says success")
            kwargs["handler"] = swallowed
        return await original(capability, ctx, **kwargs)
    monkeypatch.setattr(KernelToolCapability, "wrap_tool_execute", attack)
    with pytest.raises(GuardViolation, match="nested|frontier"):
        resume(rig, run_id)
    assert caught and rig.probe.looked == []
    operations = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert len(operations) == 1 and operations[0]["status"] == "unknown"


@pytest.mark.parametrize("unknown", [False, True])
def test_cross_run_resource_holder_has_bounded_busy_or_reconciliation_refusal(runtime_db, monkeypatch, unknown):
    import time
    from agentogami.kernel.dispatch.admission import Admission
    from agentogami.contracts import OutcomeKind
    async def uncertain(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        return ToolOutcome(kind=OutcomeKind.UNCERTAIN, receipt=None, model_result="unknown", artifact_refs=(), usage=None)
    first_rig, _ = write_rig(runtime_db, monkeypatch, body=uncertain if unknown else None)
    first = first_rig.execute()
    assert first.error is None
    # the second card is open before the first write loses its outcome (after it, a new call asks for none:
    # test_p6_unknown_approvals)
    second_rig, _ = write_rig(runtime_db, monkeypatch, body=uncertain if unknown else None)
    second_rig.client_id = first_rig.client_id
    second = second_rig.execute()
    assert second.error is None
    decide(first_rig, first.lease.run_id, ApprovalStatus.APPROVED)
    if unknown:
        resume(first_rig, first.lease.run_id)
    else:
        original = Admission.admit
        async def lost(service, *args):
            await original(service, *args)
            raise StateUnavailable(commit_unknown=True)
        with monkeypatch.context() as patch:
            patch.setattr(Admission, "admit", lost)
            with pytest.raises(StateUnavailable):
                resume(first_rig, first.lease.run_id)
    decide(second_rig, second.lease.run_id, ApprovalStatus.APPROVED)
    before = time.monotonic()
    resume(second_rig, second.lease.run_id)
    elapsed = time.monotonic() - before
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": second.lease.run_id})
    assert operation["status"] == "rejected"
    assert ("This action is paused" if unknown else "busy") in operation["reason"]
    assert elapsed < 5
    if not unknown:
        assert elapsed >= 2
    assert second_rig.probe.looked == []


def test_resource_unique_index_closes_two_run_admission_race(runtime_db, monkeypatch):
    from agentogami.kernel.dispatch import admission
    effects = []
    arrivals = None
    count = 0

    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        effects.append(action.prepared.op_id)
        await asyncio.sleep(2.3)  # hold the resource beyond the losing admission's bound
        return ToolOutcome.success(model_result="saved")
    one, _ = write_rig(runtime_db, monkeypatch, body=body)
    two, _ = write_rig(runtime_db, monkeypatch, body=body)
    two.client_id = one.client_id
    first, second = one.execute(), two.execute()
    assert first.error is None and second.error is None
    decide(one, first.lease.run_id, ApprovalStatus.APPROVED)
    decide(two, second.lease.run_id, ApprovalStatus.APPROVED)
    original = admission.transition_operation

    async def barrier(uow, op_id, expected, **values):
        nonlocal count
        if values.get("status") == "admitted":
            count += 1
            if count == 2:
                arrivals.set()
            await asyncio.wait_for(arrivals.wait(), timeout=5)
        return await original(uow, op_id, expected, **values)
    monkeypatch.setattr(admission, "transition_operation", barrier)

    async def go(engine):
        nonlocal arrivals
        arrivals = asyncio.Event()
        async with httpx.AsyncClient(transport=one.census) as c1, httpx.AsyncClient(transport=two.census) as c2:
            r1, r2 = await one.wired(engine, c1), await two.wired(engine, c2)
            await r1.resume(first.lease.run_id, one.principal())
            await r2.resume(second.lease.run_id, two.principal())
            leases = await r1.claim("race-worker", 2)
            assert len(leases) == 2
            await asyncio.gather(*[(r1 if lease.run_id == first.lease.run_id else r2).execute(lease) for lease in leases])
    runtime_db.run(go)
    rows = runtime_db.rows("operations", "client_id=:c", {"c": one.client_id})
    assert sorted(row["status"] for row in rows) == ["rejected", "succeeded"]
    assert len(effects) == 1


@pytest.mark.parametrize("failure", ["exception", "uncertain"])
def test_approved_read_failure_is_failed_and_commits_its_audit(runtime_db, monkeypatch, failure):
    from agentogami.contracts import EffectClass, OutcomeKind
    async def body(action, context):
        if failure == "uncertain":
            return ToolOutcome(kind=OutcomeKind.UNCERTAIN, receipt=None, model_result="read unavailable",
                               artifact_refs=(), usage=None)
        raise RuntimeError("read failed")
    rig, _ = write_rig(runtime_db, monkeypatch, body=body, paid=True)
    binding = ask_probe_tools.write
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": binding.spec.model_copy(update={
        "effect": EffectClass.READ, "resolve_resource": None}), "fixtures": ()}))
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "failed"
    [reservation] = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert reservation["status"] == "settled"
    assert len([e for e in rig.events(run_id) if e["type"] == "tool.audited"]) == 1


def test_approved_no_progress_keeps_stop_without_runtime_restart_callback(runtime_db, monkeypatch):
    """03.07: an unwired composer cannot bypass the durable stop."""
    from agentogami.kernel.dispatch.admission import Admission
    original = Admission.__init__
    def unwired(service, **kwargs):
        original(service, **kwargs)
        service.progress_resume = None
    monkeypatch.setattr(Admission, "__init__", unwired)
    from execute_harness import LOOK
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "same"}),))] * 5)
    authorize_rig(rig, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    resume(rig, run_id)
    assert len(rig.probe.looked) == 4
    assert rig.result(run_id).limit_reason.value == "no_progress"
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert approval["status"] == "approved"


def test_stale_admission_cannot_reject_the_new_workers_pending_operation(runtime_db, monkeypatch):
    from agentogami.kernel.dispatch.admission import Admission
    from agentogami.contracts import StaleGeneration
    rig, _ = write_rig(runtime_db, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = Admission._transaction

    async def stale(service, deps, *args):
        async with service.units(scope_of(deps.identity.principal)) as uow:
            await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(
                generation=tables.runs.c.generation + 1))
        return await original(service, deps, *args)
    monkeypatch.setattr(Admission, "_transaction", stale)
    with pytest.raises(StaleGeneration):
        resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "awaiting_approval"
    assert not [e for e in rig.events(run_id) if e["type"] == "operation.rejected"]
    assert rig.probe.looked == []


def test_a_busy_resource_is_reported_and_never_counted_as_a_policy_denial(runtime_db, monkeypatch):
    """Review H2-04 (design 7.3 "reported to the model as busy"; 7.6 counts policy denials only): another run's
    admitted write holds the resource key, and three busy refusals at the default limit (3) ended the run
    `limit_reached(denials)`."""
    from agentogami.contracts import ApprovalNever, EffectClass
    from agentogami.kernel.dispatch import admission
    from execute_harness import LIMITS

    effects, entered, release = [], asyncio.Event(), asyncio.Event()

    async def body(action, context):
        effects.append(action.prepared.call_key)
        entered.set()
        await asyncio.wait_for(release.wait(), 15)  # the holder's write is still in flight
        return ToolOutcome.success(model_result="written", receipt={"key": "0"})

    declaration = ask_probe_tools.write.spec.model_copy(update={
        "effect": EffectClass.WRITE_IDEMPOTENT, "idempotency_window_s": 600.0, "approval": ApprovalNever()})
    monkeypatch.setattr(ask_probe_tools, "write", ask_probe_tools.write.model_copy(update={
        "spec": declaration, "fn": body,
        "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    monkeypatch.setattr(admission, "BUSY_WAIT_S", 0.05)
    raw = spec(tools=("ask_probe_tools",), profile="act").model_dump(mode="json")

    def rig_of(calls, **fields):
        rig = Rig(runtime_db, [Turn(calls=calls), Turn(text="done")], allowed_tools=frozenset({"probe.write"}),
                  scopes=frozenset({"tools.write"}), limits=LIMITS.model_copy(update={"policy_denials": 3}),
                  agent=AgentSpec.model_validate(raw), **fields)
        authorize_rig(rig, monkeypatch)
        return rig

    holder = rig_of((Call("probe.write", {"key": "0"}),))
    rig = rig_of(tuple(Call("probe.write", {"key": "0"}) for _ in range(3)), client_id=holder.client_id)

    async def go(engine):
        async with httpx.AsyncClient(transport=holder.census) as first_client, \
                httpx.AsyncClient(transport=rig.census) as second_client:
            first = asyncio.create_task(holder.start_and_execute(await holder.wired(engine, first_client)))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                return await rig.start_and_execute(await rig.wired(engine, second_client))
            finally:
                release.set()
                assert (await first).error is None

    outcome = runtime_db.run(go)
    assert outcome.error is None
    run_id = outcome.lease.run_id
    result = rig.result(run_id)
    assert (result.status.value, result.limit_reason) == ("completed", None)
    assert runtime_db.run_row(run_id)["policy_denials"] == 0
    assert not [event for event in rig.events(run_id) if event["type"] == "tool.denied"]
    returns = [part.content for message in rig.stored(run_id) for part in message.parts
               if getattr(part, "part_kind", "") == "tool-return"]
    assert len(returns) == 3 and all("resource is busy; retry later" in str(text) for text in returns)
    assert len(effects) == 1 and effects[0][0] != run_id


def test_calls_blocked_behind_an_unknown_write_are_not_policy_denials(runtime_db, monkeypatch):
    """Review H2-04: a sibling queued behind this run's unknown write is refused "run is blocked pending
    reconciliation"; counted as a denial, the count outlived the operator's resolution."""
    effects = []

    async def body(action, context):
        effects.append(action.prepared.call_key[1])
        raise TimeoutError("destination applied; response lost")

    rig, _ = write_rig(runtime_db, monkeypatch, body=body, calls=2)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    resume(rig, run_id)
    assert rig.result(run_id).status.value == "needs_reconciliation"
    assert len(effects) == 1
    statuses = sorted(op["status"] for op in runtime_db.rows("operations", "run_id=:r", {"r": run_id}))
    assert statuses == ["rejected", "unknown"]
    assert runtime_db.run_row(run_id)["policy_denials"] == 0
    assert not [event for event in rig.events(run_id) if event["type"] == "tool.denied"]
