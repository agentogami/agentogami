"""03.16: recovered-generation attempts and independently returning old workers."""
import httpx
import pytest
import asyncio
from dataclasses import replace

from agentogami.contracts import ApprovalStatus, EffectClass, LookupAbsent, LookupFound, OutcomeKind, StateUnavailable, ToolOutcome
from agentogami.kernel.dispatch.admission import Admission
from agentogami.kernel.dispatch.receipt import bounded_receipt
from agentogami.kernel.state import SqlUnitOfWorkFactory
from test_dispatch_admission import write_rig, write_fixture, resume
from agentogami.testing.reference.writes import DESTINATION, lookup as destination_lookup
from test_runtime_approval_resume import decide

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("effect,kind", [("write_idempotent", "send"), ("write_reconcilable", "lookup")])
def test_recovery_mcp_keeps_committed_key_and_fresh_generation_permit(runtime_db, monkeypatch, effect, kind):
    from execute_harness import committed
    from test_mcp_writes import WriteServer, write_rig as mcp_write_rig, REF
    from test_mcp_execution import execute
    server = WriteServer(effect)
    rig, _ = mcp_write_rig(runtime_db, monkeypatch, server, effect)
    first = execute(rig, server)
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)

    async def unavailable(*args, **kwargs):
        raise StateUnavailable(commit_unknown=False)  # original physical send applied; no followup/outcome yet

    with monkeypatch.context() as fault:
        fault.setattr(Admission, "followup", unavailable)
        with pytest.raises(StateUnavailable):
            resume(rig, run_id)
    [original] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert original["status"] == "admitted" and len(server.calls) == 1
    key = original["idempotency_key"]
    assert server.calls[0]["params"]["arguments"] == {"key": "one", REF: key}
    assert len(server.destination.effects) == 1
    requests = len(rig.census.requests)
    recovered_generation = []

    async def reconcile(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            server.engine = engine
            rig.clock.advance(31)
            await runtime.recover(run_id)
            recovered_generation.append((await committed(engine,
                "SELECT generation FROM runs WHERE run_id=:r", {"r": run_id}))[0]["generation"])
            before = await runtime.result(run_id, rig.principal())
            assert await recovery(runtime, rig).reconcile_admitted(run_id) == ()
            assert (await runtime.result(run_id, rig.principal())).status == before.status
    runtime_db.run(reconcile)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded" and operation["idempotency_key"] == key
    assert operation["args"] == {"key": "one"} and len(server.destination.effects) == 1
    assert [call.kind for call in server.destination.calls] == ["send", kind]
    expected = {"key": "one", REF: key} if kind == "send" else {REF: key}
    assert server.calls[1]["params"]["arguments"] == expected
    attempts = [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    assert len(attempts) == len(server.calls) == 2
    assert attempts[-1]["payload"]["generation"] == recovered_generation[0] > original["generation"]
    assert attempts[-1]["payload"]["purpose"] == ("tool" if kind == "send" else "lookup")
    assert server.acknowledged == [(attempts[0]["attempt_id"],), tuple(event["attempt_id"] for event in attempts)]
    assert len(rig.census.requests) == requests


def recovery(runtime, rig):
    from agentogami.kernel.dispatch.reconciliation import OperationRecovery
    return OperationRecovery(runtime._units, rig.client_id,
        authority=runtime._assembler._authority,
        bind=runtime._assembler.recovery_binding, fence=runtime._fence_recovered, clock=rig.clock,
        deps=runtime._recovery_deps, budget=rig.budget, spec_ref=runtime._spec_ref)


def admitted_write(db, monkeypatch, *, rig=None):
    if rig is None:
        rig, _ = write_rig(db, monkeypatch, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    original = Admission.admit
    captured = {}

    async def lost(service, deps, prepared, tool, check_live):
        admitted = await original(service, deps, prepared, tool, check_live)
        captured.update(service=service, deps=deps, prepared=prepared, tool=tool, admitted=admitted)
        raise StateUnavailable(commit_unknown=True)

    with monkeypatch.context() as fault:
        fault.setattr(Admission, "admit", lost)
        with pytest.raises(StateUnavailable):
            resume(rig, run_id)
    assert not rig.probe.looked
    return rig, run_id, captured


def test_reconcile_admitted_and_late_receipts(runtime_db, monkeypatch):
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            before = await runtime.result(run_id, rig.principal())
            service = held["service"]
            service.units = SqlUnitOfWorkFactory(engine)
            service.budget = rig.budget
            uncertain = ToolOutcome(kind=OutcomeKind.UNCERTAIN, receipt=None,
                                    model_result=None, artifact_refs=(), usage=None)
            await service.outcome(held["deps"], held["admitted"], uncertain, bounded_receipt(uncertain))
            late = ToolOutcome.success(receipt={"destination": "applied"}, model_result="saved")
            await service.outcome(held["deps"], held["admitted"], late, bounded_receipt(late))
            await service.outcome(held["deps"], held["admitted"], late, bounded_receipt(late))
            after = await runtime.result(run_id, rig.principal())
            assert before.status == after.status
            assert not after.unresolved_operations
    runtime_db.run(go)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded"
    assert operation["receipt"]["destination"] == {"destination": "applied"}
    [reservation] = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert reservation["status"] == "settled" and reservation["actual"] == 19
    assert len([event for event in rig.events(run_id) if event["type"] == "operation.late_receipt"]) == 2


@pytest.mark.parametrize("origin", [None, "2.bad", "999.0.0"])
def test_contract_refusal_blocks_recovery_but_retains_old_worker_receipt(runtime_db, monkeypatch, origin):
    from agentogami.contracts import IncompatibleContract
    from agentogami.kernel.state import tables

    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    requests = len(rig.census.requests)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            # Deliberately unsafe synthetic provenance, independent of package.
            async with engine.begin() as connection:
                await connection.execute(tables.runs.update().where(tables.runs.c.run_id == run_id)
                                         .values(contracts_version=origin))
            from test_runtime_recover import snapshot_of
            before = await snapshot_of(engine)
            with pytest.raises(IncompatibleContract):
                await recovery(runtime, rig).reconcile_admitted(run_id)
            assert await snapshot_of(engine) == before
            # This is completion of already admitted old I/O, not permission to
            # execute again. Its actual receipt and measured usage must survive.
            service = held["service"]
            service.units = SqlUnitOfWorkFactory(engine)
            service.budget = rig.budget
            late = ToolOutcome.success(receipt={"destination": "already applied"}, model_result="saved")
            await service.outcome(held["deps"], held["admitted"], late, bounded_receipt(late))
            result = await runtime.result(run_id, rig.principal())
            assert not result.unresolved_operations

    runtime_db.run(go)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded"
    assert operation["receipt"]["destination"] == {"destination": "already applied"}
    [reservation] = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert reservation["status"] == "settled" and reservation["actual"] == 19
    assert runtime_db.run_row(run_id)["contracts_version"] == origin
    assert len(rig.census.requests) == requests
    assert not rig.probe.looked


def test_the_scanner_gives_up_a_run_of_an_incompatible_contract_once_and_still_reconciles_it_on_a_compatible_release(
        runtime_db, monkeypatch, caplog):
    """The full-stack run: the scanner retried a stalled run whose stored contract this release cannot read on every pass, one
    WARNING each time for hours. Through the real reconciler: the first pass recovers it and is refused once; the run is given
    up with one WARNING, and the later passes write nothing and log nothing for it. The same run under a compatible stamp (the
    release that can read it) is reconciled on that scanner's first pass, as before."""
    import logging
    from agentogami.contracts import CONTRACTS_VERSION
    from agentogami.hosts.scanner import Scanner
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    from test_runtime_recover import snapshot_of

    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    seen = {}

    async def stamp(engine, origin):
        async with engine.begin() as connection:
            await connection.execute(tables.runs.update().where(tables.runs.c.run_id == run_id).values(contracts_version=origin))

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await stamp(engine, "999.0.0")   # written by a release whose stored contract this one cannot read
            scanner = Scanner(runtime, every_s=60.0, reconcile=recovery(runtime, rig).reconcile_admitted)
            with caplog.at_level(logging.WARNING, logger="agentogami.hosts.scanner"):
                await scanner.scan_once()        # recovers the dead worker's lease (SQL only), then reconciliation is refused
                before = await snapshot_of(engine)
                for _ in range(3):
                    await scanner.scan_once()
                seen["unchanged"] = await snapshot_of(engine) == before
            seen["given_up"] = scanner.given_up
            seen["warnings"] = [r.getMessage() for r in caplog.records if run_id in r.getMessage()]
            async with engine.connect() as connection:
                seen["held"] = (await connection.execute(select(tables.operations.c.status).where(
                    tables.operations.c.run_id == run_id))).scalar_one()
            await stamp(engine, CONTRACTS_VERSION)   # the release that reads it
            await Scanner(runtime, every_s=60.0, reconcile=recovery(runtime, rig).reconcile_admitted).scan_once()

    runtime_db.run(go)
    assert len(seen["warnings"]) == 1 and "cannot read" in seen["warnings"][0], seen["warnings"]
    assert set(seen["given_up"]) == {run_id}
    assert seen["unchanged"], "the later passes write nothing"
    assert seen["held"] == "admitted", "the given-up run's write is left as it is, never looked up or resent"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] != "admitted", "a compatible release still reconciles it"


@pytest.mark.parametrize("effect,lookup,expected", [
    ("read", None, "failed"), ("write_unsafe", None, "unknown"),
    ("write_idempotent", None, "succeeded"),
    ("write_reconcilable", "found", "succeeded"),
    ("write_reconcilable", "absent", "succeeded"),
])
def test_recovery_uses_acknowledged_attempts_and_existing_matrix(runtime_db, monkeypatch, effect, lookup, expected):
    import ask_probe_tools
    from agentogami.kernel.dispatch.reconciliation import OperationRecovery
    effects, lookups = [], []
    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        effects.append(action)
        return ToolOutcome.success(receipt={"saved": True}, model_result="saved")
    async def observe(key, context):
        if DESTINATION.get() is not None:
            return await destination_lookup(key, context)
        lookups.append(key)
        return LookupFound(receipt={"saved": True}) if lookup == "found" else LookupAbsent()
    binding = ask_probe_tools.write
    spec = binding.spec.model_copy(update={"effect": EffectClass(effect),
        "idempotency_window_s": 3600 if effect == "write_idempotent" else None,
        "lookup_outcome": observe if lookup else None})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": spec, "fn": body,
        "fixtures": (() if effect == "read" else (
            write_fixture(spec, body, {"key": "0"}, "probe:0", {"key": "0"}),))}))
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            reconciler = OperationRecovery(runtime._units, rig.client_id,
                authority=runtime._assembler._authority,
                bind=runtime._assembler.recovery_binding, fence=runtime._fence_recovered, clock=rig.clock,
                deps=runtime._recovery_deps, budget=rig.budget, spec_ref=runtime._spec_ref)
            unresolved = await reconciler.reconcile_admitted(run_id)
            assert unresolved == ((held["admitted"].operation.op_id,) if expected == "unknown" else ())
            assert await reconciler.reconcile_admitted(run_id) == unresolved
            assert (await runtime.result(run_id, rig.principal())).status.value == "interrupted"
    runtime_db.run(go)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == expected
    assert len(effects) == int(effect == "write_idempotent" or lookup == "absent")
    assert len(lookups) == int(lookup is not None)
    attempts = [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]
    assert len(attempts) == 1 + len(effects) + len(lookups)
    assert len({event["attempt_id"] for event in attempts}) == len(attempts)
    [original] = runtime_db.rows("reservations", "attempt_id=:a", {"a": held["admitted"].attempt_id})
    assert original["status"] == "held", "recovery cannot fabricate original usage"


@pytest.mark.parametrize("answer,stop", [("found", "cancel"), ("absent", "cancel"),
                                          ("found", "deadline"), ("absent", "deadline"),
                                          ("found", "authority"), ("absent", "authority"),
                                          ("found", "policy"), ("absent", "policy")])
def test_recovery_lookup_after_stop_never_resends(runtime_db, monkeypatch, answer, stop):
    import ask_probe_tools
    observed, sent = [], []
    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        sent.append(action)
        return ToolOutcome.success(receipt={"saved": True}, model_result="saved")
    async def lookup(key, context):
        if DESTINATION.get() is not None:
            return await destination_lookup(key, context)
        observed.append(key)
        return LookupFound(receipt={"saved": True}) if answer == "found" else LookupAbsent()
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"effect": EffectClass.WRITE_RECONCILABLE,
                                                "lookup_outcome": lookup})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"fn": body, "spec": declaration,
        "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            if stop == "cancel":
                await runtime.cancel(run_id, rig.principal())
            elif stop == "deadline":
                rig.clock.advance(10000)
            elif stop == "authority":
                runtime._assembler._authority.missing = True
            elif stop == "policy":
                from agentogami.contracts import PolicySpec
                from agentogami.kernel.policy import scope_of
                from agentogami.kernel.policy.revisions import record_revision
                raw = rig.agent.policy.model_dump(mode="json")
                raw["controls"] = [{"mode": "emergency_stop"}]
                async with runtime._units(scope_of(rig.principal())) as uow:
                    await record_revision(uow, rig.client_id, PolicySpec.model_validate(raw),
                                          author="operator", effective_at=rig.clock())
            before = await runtime.result(run_id, rig.principal())
            assert await recovery(runtime, rig).reconcile_admitted(run_id) == ()
            assert (await runtime.result(run_id, rig.principal())).status == before.status
    runtime_db.run(go)
    assert len(observed) == 1 and not sent
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == ("succeeded" if answer == "found" else "failed")
    attempts = [e for e in rig.events(run_id) if e["type"] == "operation.attempt"]
    assert len(attempts) == 2 and attempts[-1]["payload"]["purpose"] == "lookup"


@pytest.mark.parametrize("final", ["known", "omitted", "operator"])
def test_recovery_late_conflict_preserves_final_evidence(runtime_db, monkeypatch, final):
    from test_operator_resolution import queue
    from agentogami.contracts import OperationResolution
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            service = held["service"]
            service.units, service.budget = runtime._units, rig.budget
            first = ToolOutcome.success(receipt={"saved": "a" * 70000 if final == "omitted" else 1}, model_result="ok")
            if final == "operator":
                first = ToolOutcome(kind=OutcomeKind.UNCERTAIN, receipt=None, model_result=None,
                                    artifact_refs=(), usage=None)
            await service.outcome(held["deps"], held["admitted"], first, bounded_receipt(first))
            if final == "operator":
                actor = rig.principal().model_copy(update={"subject_id": "operator", "scopes": frozenset({"operator"})})
                await queue(engine, rig, actor).resolve_operation(held["admitted"].operation.op_id,
                    OperationResolution.NOT_APPLIED, {"ticket": "kept"}, actor)
            late = ToolOutcome.success(receipt={"saved": "b" * 70000 if final == "omitted" else True}, model_result="different")
            for _ in range(2):
                await service.outcome(held["deps"], held["admitted"], late, bounded_receipt(late))
            assert (await runtime.result(run_id, rig.principal())).status.value == "interrupted"
    runtime_db.run(go)
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == ("resolved" if final == "operator" else "succeeded")
    if final == "operator":
        assert op["resolution"] == "not_applied" and op["evidence"] == {"ticket": "kept"}
    else:
        assert op["receipt"]["model_result"] == "ok"
    events = [e for e in rig.events(run_id) if e["type"] == "operation.late_receipt"]
    assert len(events) == 2 and events[-1]["payload"]["conflict"] is True


def test_recovery_receipt_requires_exact_attempt_identity(runtime_db, monkeypatch):
    from agentogami.contracts import GuardViolation
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            service = held["service"]
            service.units, service.budget = runtime._units, rig.budget
            result = ToolOutcome.success(receipt={"saved": True}, model_result="ok")
            altered = held["deps"].model_copy(update={"identity": held["deps"].identity.model_copy(update={"run_id": "other"})})
            for deps, admission in [(altered, held["admitted"]),
                                    (held["deps"], replace(held["admitted"], attempt_id="not-acknowledged")),
                                    (held["deps"], replace(held["admitted"], price=None))]:
                with pytest.raises(GuardViolation):
                    await service.outcome(deps, admission, result, bounded_receipt(result))
            receipt = bounded_receipt(result)
            receipt["destination"] = {"saved": 1}
            with pytest.raises(GuardViolation):
                await service.outcome(held["deps"], held["admitted"], result, receipt)
    runtime_db.run(go)
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "admitted"


@pytest.mark.parametrize("envelope", ["receipt", "settlement"])
@pytest.mark.parametrize("field", ["args", "preconditions"])
@pytest.mark.parametrize("substitution", ["boolean", "custom_equality"])
def test_recovery_outcome_refuses_substituted_operation_storage(
    runtime_db, monkeypatch, envelope, field, substitution,
):
    from pydantic import BaseModel
    from types import MappingProxyType
    import ask_probe_tools
    from agentogami.contracts import AgentSpec, GuardViolation
    from execute_harness import Call, Rig, Turn, spec
    from test_dispatch_admission import authorize_rig

    class NumericArgs(BaseModel):
        key: str
        n: int

    class EqualNumber(int):
        def __eq__(self, other):
            return True

        def __ne__(self, other):
            return False

    binding = ask_probe_tools.write
    from agentogami.contracts import ToolCost
    declaration = binding.spec.model_copy(update={"input_model": NumericArgs,
        "cost": ToolCost(per_call=19), "resolve_preconditions": lambda args, ctx: {"n": 1}})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": declaration,
        "fixtures": (write_fixture(declaration, binding.fn, {"key": "0", "n": 1}, "probe:0",
                                   {"key": "0", "n": 1}),)}))
    raw = spec(tools=("ask_probe_tools",), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {"probe.write": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    rig = Rig(runtime_db, [Turn(calls=(Call("probe.write", {"key": "0", "n": 1}),)), Turn(text="done")],
        allowed_tools=frozenset({"probe.write"}), scopes=frozenset({"tools.write"}),
        agent=AgentSpec.model_validate(raw))
    authorize_rig(rig, monkeypatch)
    rig, run_id, held = admitted_write(runtime_db, monkeypatch, rig=rig)
    original = held["admitted"]
    values = dict(getattr(original.operation, field))
    values["n"] = True if substitution == "boolean" else EqualNumber(99)
    altered = replace(original, operation=original.operation.model_copy(update={field: MappingProxyType(values)}))
    # A retained digest and every server ID are identical; Python equality still
    # accepts both attacks, but neither describes the admitted action's storage.
    assert getattr(altered.operation, field) == getattr(original.operation, field)

    async def go(engine):
        service = held["service"]
        service.units, service.budget = SqlUnitOfWorkFactory(engine), rig.budget
        result = ToolOutcome.success(receipt={"saved": True}, model_result="ok")
        with pytest.raises(GuardViolation):
            await service.outcome(held["deps"], altered if envelope == "receipt" else original,
                result, bounded_receipt(result),
                settlements=[(altered if envelope == "settlement" else original, result)])
    runtime_db.run(go)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "admitted" and operation["receipt"] is None
    [hold] = runtime_db.rows("reservations", "attempt_id=:a", {"a": original.attempt_id})
    assert hold["status"] == "held" and hold["actual"] is None
    assert not [event for event in rig.events(run_id)
                if event["type"] in ("operation.outcome", "operation.late_receipt")]


@pytest.mark.parametrize("required_alias", [False, True])
def test_recovery_contributed_write_preserves_declared_typed_arguments(runtime_db, monkeypatch, required_alias):
    from pydantic import Field
    from pydantic_ai import Tool
    from pydantic_ai.toolsets import FunctionToolset
    from sqlalchemy import select
    from approval_resume_probe_tools import Item, TypedArgs
    from agentogami.contracts import ApprovalAlways, AgentSpec, CapabilityParts, ToolCost, ToolSpec, ToolsetBinding
    from agentogami.kernel.compose import Composer
    from agentogami.kernel.dispatch import authorized_action
    from agentogami.kernel.state import tables
    from agentogami.testing.census import Minted, Redeemed, ToolCensus
    from agentogami.testing.fakes.connector import FakeConnector
    from execute_harness import Call, Rig, Turn, spec
    from test_capability_assembly import PartsDescriptor, _catalog
    from test_dispatch_admission import authorize_rig
    from compose_harness import EXAMPLE

    class RequiredItem(Item):
        asset_id: str = Field(validation_alias="incoming", serialization_alias="outgoing")

    class RequiredArgs(TypedArgs):
        item: RequiredItem

    item_type, input_model = (RequiredItem, RequiredArgs) if required_alias else (Item, TypedArgs)
    destination, census, checked = FakeConnector("WRITE_IDEMPOTENT"), ToolCensus(), []
    canonical = {"item": {"outgoing": "99", "display_id": "99"}, "tag": "default-tag"}

    async def sdk_write(item, tag="default-tag"):
        if DESTINATION.get() is not None:
            action = authorized_action()
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        # This is the actual callback registered before the first composition;
        # only the destination is fake. Recovery must not replace this callback.
        assert type(item) is item_type and item.asset_id == item.display_id == "99"
        assert tag == "default-tag"
        action = authorized_action()
        assert action is not None and action.prepared.model_dump(mode="json")["args"] == canonical
        assert len(census.of(Minted)) == len(census.of(Redeemed)) == 1
        assert census.of(Minted)[0].token == census.of(Redeemed)[0].token
        async with rig.probe.engine.connect() as connection:
            attempts = (await connection.execute(select(tables.outbox_events).where(
                tables.outbox_events.c.run_id == action.prepared.call_key[0],
                tables.outbox_events.c.type == "operation.attempt",
            ).order_by(tables.outbox_events.c.seq))).mappings().all()
            assert len(attempts) == 2
            assert attempts[-1]["attempt_id"] == action.reservation_id
            assert attempts[-1]["payload"]["generation"] == action.generation
            assert attempts[-1]["payload"]["purpose"] == "tool"
        checked.append((item.asset_id, item.display_id, tag, action))
        receipt = await destination.send(canonical, key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result="saved")

    sdk_write.__annotations__.update(item=item_type, tag=str)
    offered = FunctionToolset([Tool(sdk_write, name="probe.typed_write")])
    declaration = ToolSpec(name="probe.typed_write", version="1", input_model=input_model,
        effect=EffectClass.WRITE_IDEMPOTENT, idempotency_window_s=3600, approval=ApprovalAlways(),
        scopes=frozenset({"tools.write"}), cost=ToolCost(per_call=19),
        resolve_resource=lambda args, ctx: "probe:asset:" + args.item.asset_id)
    fixture = write_fixture(declaration, offered.call_tool, {"item": {"incoming": "99"}},
                            "probe:asset:99", canonical)
    parts = CapabilityParts(toolsets=(ToolsetBinding(toolset=offered, specs=(declaration,)),), fixtures=(fixture,))
    catalog = _catalog(monkeypatch, alpha=PartsDescriptor("alpha", lambda ctx: parts))
    raw = spec(tools=(), profile="act").model_dump(mode="json")
    raw["capabilities"] = {"alpha": {}}
    raw["policy"]["approvals"] = {declaration.name: {"reviewers": {"role": "supervisor", "not_requester": True}}}
    rig = Rig(runtime_db, [Turn(calls=(Call(declaration.name, {"item": {"incoming": "99"}}),)), Turn(text="done")],
        allowed_tools=frozenset({declaration.name}), scopes=frozenset({"tools.write"}),
        observer=census, agent=AgentSpec.model_validate(raw))
    authorize_rig(rig, monkeypatch)
    original_init = Composer.__init__

    def contributed(self, **kwargs):
        original_init(self, **kwargs, catalog=catalog, client_root=EXAMPLE)
    monkeypatch.setattr(Composer, "__init__", contributed)
    rig, run_id, held = admitted_write(runtime_db, monkeypatch, rig=rig)
    assert held["admitted"].operation.model_dump(mode="json")["args"] == canonical
    assert not checked and not destination.calls and not census.of(Minted)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            reference = runtime._spec_ref
            assembled = await runtime._assembler.assemble(reference)
            runtime._assembler.check(assembled.engine)
            assert runtime._assembler._assembled_fixtures(reference)[1][declaration.name] == offered.call_tool
            assert offered.tools[declaration.name].function is sdk_write
            assert await recovery(runtime, rig).reconcile_admitted(run_id) == ()
            assert await recovery(runtime, rig).reconcile_admitted(run_id) == ()
    runtime_db.run(go)
    assert len(checked) == len(destination.calls) == len(destination.effects) == 1
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded" and operation["args"] == canonical
    assert operation["resource_key"] == "probe:asset:99"
    [original_hold] = runtime_db.rows("reservations", "attempt_id=:a", {"a": held["admitted"].attempt_id})
    assert original_hold["status"] == "held" and original_hold["actual"] is None
    [new_hold] = runtime_db.rows("reservations", "attempt_id=:a", {"a": checked[0][3].reservation_id})
    assert new_hold["status"] == "settled" and new_hold["actual"] == 19
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert approval["status"] == "consumed"


@pytest.mark.parametrize("shape", ["omitted_default", "top_level_alias"])
def test_recovery_native_write_retains_admitted_top_level_shape(runtime_db, monkeypatch, shape):
    from pydantic import BaseModel, Field
    from sqlalchemy import select
    import ask_probe_tools
    from agentogami.contracts import AgentSpec, ToolBinding, ToolCost
    from agentogami.kernel.state import tables
    from execute_harness import Call, Rig, Turn, spec
    from test_dispatch_admission import authorize_rig

    class DefaultArgs(BaseModel):
        key: str
        tag: str = "default-tag"

    class AliasArgs(BaseModel):
        asset_id: str = Field(validation_alias="incoming")

    wire = {"key": "0"} if shape == "omitted_default" else {"incoming": "99"}
    received = []

    async def native_write(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        assert action.prepared.model_dump(mode="json")["args"] == wire
        async with rig.probe.engine.connect() as connection:
            attempts = (await connection.execute(select(tables.outbox_events).where(
                tables.outbox_events.c.run_id == action.prepared.call_key[0],
                tables.outbox_events.c.type == "operation.attempt",
            ).order_by(tables.outbox_events.c.seq))).mappings().all()
            assert len(attempts) == 2 and attempts[-1]["attempt_id"] == action.reservation_id
            assert attempts[-1]["payload"]["generation"] == action.generation
        received.append(action)
        return ToolOutcome.success(receipt={"saved": True}, model_result="saved")

    declaration = ask_probe_tools.write.spec.model_copy(update={
        "input_model": DefaultArgs if shape == "omitted_default" else AliasArgs,
        "effect": EffectClass.WRITE_IDEMPOTENT, "idempotency_window_s": 3600,
        "cost": ToolCost(per_call=19),
        "resolve_resource": lambda args, ctx: "probe:" + (args.key if shape == "omitted_default" else args.asset_id)})
    # Register this original native callback before any composition or admission.
    monkeypatch.setattr(ask_probe_tools, "write", ToolBinding(spec=declaration, fn=native_write,
        fixtures=(write_fixture(declaration, native_write, wire,
                                "probe:0" if shape == "omitted_default" else "probe:99", wire),)))
    raw = spec(tools=("ask_probe_tools",), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {"probe.write": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    rig = Rig(runtime_db, [Turn(calls=(Call("probe.write", wire),)), Turn(text="done")],
        allowed_tools=frozenset({"probe.write"}), scopes=frozenset({"tools.write"}),
        agent=AgentSpec.model_validate(raw))
    authorize_rig(rig, monkeypatch)
    rig, run_id, held = admitted_write(runtime_db, monkeypatch, rig=rig)
    assert held["admitted"].operation.model_dump(mode="json")["args"] == wire
    assert received == []

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            assert await recovery(runtime, rig).reconcile_admitted(run_id) == ()
    runtime_db.run(go)
    assert len(received) == 1 and received[0].idempotency_key == held["admitted"].operation.idempotency_key
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["args"] == wire and operation["status"] == "succeeded"
    [original] = runtime_db.rows("reservations", "attempt_id=:a", {"a": held["admitted"].attempt_id})
    [followup] = runtime_db.rows("reservations", "attempt_id=:a", {"a": received[0].reservation_id})
    assert original["status"] == "held" and followup["status"] == "settled"


def test_recovery_reconstructs_declared_root_mapping_without_a_wrapper(runtime_db, monkeypatch):
    from pydantic import RootModel
    import ask_probe_tools
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"input_model": RootModel[dict[str, str]],
        "effect": EffectClass.WRITE_IDEMPOTENT, "idempotency_window_s": 3600,
        "resolve_resource": lambda args, ctx: "probe:" + args.root["key"]})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": declaration,
        "fixtures": (write_fixture(declaration, binding.fn, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            assert await recovery(runtime, rig).reconcile_admitted(run_id) == ()
    runtime_db.run(go)
    assert rig.probe.looked == [("toolu_0_0", "WRITE EFFECT")]
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["args"] == {"key": "0"} and operation["status"] == "succeeded"


@pytest.mark.parametrize("lost_ack", [False, True])
def test_recovery_attempt_commit_failure_never_replays_an_uncertain_send(runtime_db, monkeypatch, lost_ack):
    import ask_probe_tools
    from agentogami.kernel.state import SqlUnitOfWork
    sent = []
    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="ok")
        sent.append(action)
        return ToolOutcome.success(receipt={"saved": True}, model_result="ok")
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"effect": EffectClass.WRITE_IDEMPOTENT,
                                                "idempotency_window_s": 3600})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"fn": body, "spec": declaration,
        "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            reconciler = recovery(runtime, rig)
            original = SqlUnitOfWork.__aexit__
            async def broken(uow, exc_type, exc, tb):
                from agentogami.kernel.events.outbox import _queues
                queued = _queues.get(uow)
                pending = queued is not None and any(draft.type == "operation.attempt"
                    and payload.get("generation") == held["deps"].identity.generation + 1
                    for draft, payload in queued.events)
                if pending and exc is None:
                    if lost_ack:
                        await original(uow, exc_type, exc, tb)
                    else:
                        failure = StateUnavailable(commit_unknown=False)
                        await original(uow, type(failure), failure, None)
                    raise StateUnavailable(commit_unknown=lost_ack)
                return await original(uow, exc_type, exc, tb)
            with monkeypatch.context() as fault:
                fault.setattr(SqlUnitOfWork, "__aexit__", broken)
                with pytest.raises(StateUnavailable):
                    await reconciler.reconcile_admitted(run_id)
            assert not sent
            unresolved = await recovery(runtime, rig).reconcile_admitted(run_id)
            assert unresolved == ((held["admitted"].operation.op_id,) if lost_ack else ())
    runtime_db.run(go)
    assert len(sent) == (0 if lost_ack else 1)
    attempts = [e for e in rig.events(run_id) if e["type"] == "operation.attempt"]
    assert len(attempts) == 2
    [original] = runtime_db.rows("reservations", "attempt_id=:a", {"a": held["admitted"].attempt_id})
    assert original["status"] == "held"


def test_recovery_serializes_actual_pg_connections_and_acknowledges_before_send(runtime_db, monkeypatch):
    import ask_probe_tools
    from sqlalchemy import select
    from agentogami.contracts import Scope, StaleGeneration, RunFence, ReservationPurpose, Cost
    from agentogami.kernel.state import tables
    entered, release = None, None
    calls = []
    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="ok")
        calls.append(action)
        entered.set()
        await release.wait()
        return ToolOutcome.success(receipt={"saved": True}, model_result="ok")
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"effect": EffectClass.WRITE_IDEMPOTENT,
                                                "idempotency_window_s": 3600})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"fn": body, "spec": declaration,
        "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    async def go(engine):
        nonlocal entered, release
        entered, release = asyncio.Event(), asyncio.Event()
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            first = asyncio.create_task(recovery(runtime, rig).reconcile_admitted(run_id))
            await asyncio.wait_for(entered.wait(), 5)
            try:
                with pytest.raises(StaleGeneration):
                    await recovery(runtime, rig).reconcile_admitted(run_id)
                async with runtime._units(Scope.system(rig.client_id)) as uow:
                    run = await uow.runs.get(run_id)
                    attempts = (await uow.session.execute(select(tables.outbox_events.c.attempt_id).where(
                        tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "operation.attempt",
                    ))).scalars().all()
                    assert len(attempts) == 2 and calls[0].generation == run.generation
                    held_count = (await uow.session.execute(select(tables.reservations.c.status).where(
                        tables.reservations.c.attempt_id.in_(attempts)))).scalars().all()
                    assert held_count == ["held", "held"]
                with pytest.raises(StaleGeneration):
                    async with runtime._units(Scope(client_id=run.client_id, tenant_id=run.tenant_id)) as uow:
                        await rig.budget.admit(uow, "ordinary-forbidden", rig.budget.scope_keys(held["deps"].identity),
                            Cost(amount=1, currency="USD"), ReservationPurpose.LOOKUP,
                            fence=RunFence(run_id=run_id, generation=run.generation), segment_id=held["deps"].identity.segment_id)
            finally:
                release.set()
                assert await first == ()
    runtime_db.run(go)
    assert len(calls) == 1


def test_recovery_cancellation_retains_thread_receipt_and_ownership(runtime_db, monkeypatch):
    import ask_probe_tools
    import threading
    from agentogami.contracts import Scope, StaleGeneration
    from agentogami.kernel.state.repositories import OperationRepository
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    signals = []
    def sync_effect(action, context):
        entered.set()
        assert release.wait(10)
        signals.append(context.cancellation_requested())
        returned.set()
        return ToolOutcome.success(receipt={"saved": True}, model_result="ok")
    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="ok")
        return await asyncio.to_thread(sync_effect, action, context)
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"effect": EffectClass.WRITE_IDEMPOTENT,
                                                "idempotency_window_s": 3600})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"fn": body, "spec": declaration,
        "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            task = asyncio.create_task(recovery(runtime, rig).reconcile_admitted(run_id))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                with pytest.raises(StaleGeneration):
                    await recovery(runtime, rig).reconcile_admitted(run_id)
            finally:
                release.set()
            scope = Scope(client_id=rig.client_id, tenant_id=rig.principal().tenant_id)
            async def committed():
                while True:
                    async with runtime._units(scope) as uow:
                        op = await OperationRepository(uow.session, scope).get(held["admitted"].operation.op_id)
                    if op.status.value == "succeeded":
                        return
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(committed(), 5)
            assert (await runtime.result(run_id, rig.principal())).status.value == "interrupted"
    runtime_db.run(go)
    assert returned.is_set() and signals == [True]


@pytest.mark.parametrize("recovered", [False, True])
def test_recovery_receipt_retry_is_idempotent_in_storage_domain(runtime_db, monkeypatch, recovered):
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            if recovered:
                rig.clock.advance(31)
                await runtime.recover(run_id)
            service = held["service"]
            service.units, service.budget = runtime._units, rig.budget
            for number in (1, 1.0, 1):
                result = ToolOutcome.success(receipt={"value": number, "note": "<secret>receipt</secret>"}, model_result="ok")
                await service.outcome(held["deps"], held["admitted"], result, bounded_receipt(result))
    runtime_db.run(go)
    events = [e for e in rig.events(run_id) if e["type"] in ("operation.outcome", "operation.late_receipt")]
    assert len(events) == 1
    assert events[0]["type"] == ("operation.late_receipt" if recovered else "operation.outcome")


def test_recovery_durable_attempt_fences_a_reacquired_advisory_lock(runtime_db, monkeypatch):
    import ask_probe_tools
    from contextlib import asynccontextmanager
    from agentogami.kernel.dispatch import reconciliation
    from agentogami.kernel.state.advisory import advisory_lock
    entered, release = None, None
    sent = []
    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="ok")
        sent.append(action)
        entered.set()
        await release.wait()
        return ToolOutcome.success(receipt={"saved": True}, model_result="ok")
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"effect": EffectClass.WRITE_IDEMPOTENT,
                                                "idempotency_window_s": 3600})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"fn": body, "spec": declaration,
        "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    async def go(engine):
        nonlocal entered, release
        entered, release = asyncio.Event(), asyncio.Event()
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            @asynccontextmanager
            async def lost_lock(units, name):
                async with advisory_lock(units, name) as owned:
                    assert owned
                yield True  # exact post-loss condition: durable work continues without its session lock
            with monkeypatch.context() as fault:
                fault.setattr(reconciliation, "advisory_lock", lost_lock)
                first = asyncio.create_task(recovery(runtime, rig).reconcile_admitted(run_id))
                await asyncio.wait_for(entered.wait(), 5)
            try:
                assert await recovery(runtime, rig).reconcile_admitted(run_id) == (held["admitted"].operation.op_id,)
                assert len(sent) == 1
            finally:
                release.set()
                assert await first == ()
    runtime_db.run(go)
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 2
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert op["status"] == "succeeded"


@pytest.mark.parametrize("refusal", ["retention", "budget"])
def test_recovery_does_not_renew_original_retention_or_budget(runtime_db, monkeypatch, refusal):
    import ask_probe_tools
    from sqlalchemy import update
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    sent = []
    async def body(action, context):
        if DESTINATION.get() is not None:
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        sent.append(action)
        return ToolOutcome.success(model_result="unexpected")
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"effect": EffectClass.WRITE_IDEMPOTENT,
                         "idempotency_window_s": 31 if refusal == "retention" else 3600})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"fn": body, "spec": declaration,
        "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    rig, run_id, held = admitted_write(runtime_db, monkeypatch)
    approval = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            if refusal == "budget":
                async with runtime._units(scope_of(rig.principal())) as uow:
                    await uow.session.execute(update(tables.budget_scopes).where(
                        tables.budget_scopes.c.key == run_id).values(allowance=0))
            assert await recovery(runtime, rig).reconcile_admitted(run_id) == (held["admitted"].operation.op_id,)
    runtime_db.run(go)
    assert not sent and runtime_db.rows("approvals", "run_id=:r", {"r": run_id}) == approval
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 1


def _refused_binding(why):
    from contextlib import asynccontextmanager
    from agentogami.contracts import SpecRejected

    @asynccontextmanager
    async def bind(*args):
        raise SpecRejected({"refusals": [why]})
        yield  # pragma: no cover

    return bind


def test_d393_a_spec_refusal_of_a_run_that_is_not_quarantined_propagates_and_its_write_stays_admitted(runtime_db, monkeypatch):
    """Review F2 of P113 (I7): only a quarantined run (its pinned spec did not assemble at startup) has its admitted
    write recorded `unknown` with no lookup. Any other run whose binding is refused (the deployment ceiling, a target pin)
    propagates the refusal: its lookup-able write is never silently given up. A quarantined run's is marked unknown."""
    import ask_probe_tools
    from agentogami.contracts import SpecRejected
    from agentogami.kernel.dispatch.reconciliation import OperationRecovery
    observed, sent = [], []
    async def body(action, context):
        sent.append(action)
        return ToolOutcome.success(receipt={"saved": True}, model_result="saved")
    async def lookup(key, context):
        observed.append(key)
        return LookupAbsent()
    binding = ask_probe_tools.write
    declaration = binding.spec.model_copy(update={"effect": EffectClass.WRITE_RECONCILABLE, "lookup_outcome": lookup})
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"fn": body, "spec": declaration,
        "fixtures": (write_fixture(declaration, body, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    rig, run_id, _ = admitted_write(runtime_db, monkeypatch)
    sent.clear()

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(run_id)
            normal = recovery(runtime, rig)
            normal.bind = _refused_binding("candidate exceeds trusted deployment run ceiling")
            with pytest.raises(SpecRejected, match="ceiling"):
                await normal.reconcile_admitted(run_id)
            from execute_harness import committed
            [operation] = await committed(engine, "SELECT op_id, status FROM operations WHERE run_id=:r", {"r": run_id})
            assert operation["status"] == "admitted"
            quarantined = OperationRecovery(runtime._units, rig.client_id, authority=runtime._assembler._authority,
                bind=_refused_binding("skills.0: the pinned skill changed"), fence=runtime._fence_recovered,
                clock=rig.clock, deps=runtime._recovery_deps, budget=rig.budget, spec_ref=runtime._spec_ref,
                _quarantined=lambda digest: digest == runtime._spec_ref.spec_hash)
            assert await quarantined.reconcile_admitted(run_id) == (operation["op_id"],)
    runtime_db.run(go)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "unknown"
    assert observed == [] and sent == [], "no lookup and no resend"
    assert len([event for event in rig.events(run_id) if event["type"] == "operation.attempt"]) == 1, "no resend"


def test_d393_the_spec_free_view_refuses_to_claim_execute_resume_or_start(runtime_db, monkeypatch):
    """Review F5 of P113: `Runtime.spec_free()` is for recovery only (pure SQL on the run's row). Claiming,
    executing, resuming, starting or continuing on it is refused before anything is read or written."""
    from agentogami.contracts import GuardViolation
    from agentogami.kernel.runtime.lease import RunLease
    rig, run_id, _ = admitted_write(runtime_db, monkeypatch)
    before = runtime_db.rows("runs", "true", {})

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            view = runtime.spec_free()
            assert view._recovery_only and not getattr(runtime, "_recovery_only", False)
            principal = rig.principal()
            lease = object.__new__(RunLease)
            for refused in (lambda: view.claim("w", 1), lambda: view._claim_for_worker("w", 1),
                            lambda: view.execute(lease), lambda: view.run_body(lease, None),
                            lambda: view.resume(run_id, principal),
                            lambda: view.start(principal, "s", "go", "k"),
                            lambda: view._start_authenticated(principal, "s", "go", "k"),
                            lambda: view._continue_fresh(run_id, principal, "go", "k")):
                with pytest.raises(GuardViolation, match="recovery only"):
                    await refused()
    runtime_db.run(go)
    assert runtime_db.rows("runs", "true", {}) == before, "nothing was claimed, started or resumed"
