"""03.15: actual unknown effects, scoped operator decisions and explicit resume."""
import httpx
import pytest
import asyncio
import json
from pathlib import Path
from sqlalchemy import select, update, insert

from agentogami.contracts import ApprovalStatus, OperationResolution, NotFound, Conflict, StateUnavailable
from agentogami.hosts.auth import Authenticator
from agentogami.kernel.dispatch.resolution import OperatorQueue
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.state import SqlUnitOfWorkFactory, SqlUnitOfWork, tables
from agentogami.testing.fakes import FakeConnector
from test_dispatch_admission import write_rig, resume
from test_runtime_approval_resume import decide

pytestmark = pytest.mark.postgres


def unknown_run(db, monkeypatch):
    destination = FakeConnector("WRITE_UNSAFE")

    async def body(action, context):
        await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        raise TimeoutError("destination applied; response lost")

    rig, _ = write_rig(db, monkeypatch, body=body, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    resume(rig, run_id)
    [operation] = db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "unknown"
    assert rig.result(run_id).status.value == "needs_reconciliation"
    actor = rig.principal().model_copy(update={"subject_id": "operator", "scopes": frozenset({"operator"})})
    return rig, destination, run_id, operation, actor


def queue(engine, rig, actor):
    return OperatorQueue(SqlUnitOfWorkFactory(engine),
        Authenticator((), identities=[CurrentIdentity(actor, frozenset())]), clock=rig.clock)


def test_resolve_operation_unblocks_and_resumes(runtime_db, monkeypatch):
    rig, destination, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)
    evidence = {"ticket": "ops-15", "note": "destination checked"}
    before = runtime_db.rows("reservations", "run_id=:r", {"r": run_id})
    [held] = [row for row in before if row["purpose"] == "tool"]
    assert held["status"] == "held" and held["held"] == 19 and held["actual"] is None

    async def go(engine):
        service = queue(engine, rig, actor)
        with pytest.raises(NotFound):
            await service.list_unknown(rig.principal())
        with pytest.raises(NotFound):
            await service.resolve_operation(operation["op_id"], OperationResolution.APPLIED, evidence, rig.principal())
        resolved = await service.resolve_operation(operation["op_id"], OperationResolution.APPLIED, evidence, actor)
        assert resolved.status.value == "resolved"
        assert resolved.resolved_by == actor.subject_id and resolved.evidence == evidence
        assert resolved.receipt == operation["receipt"]
        assert await service.resolve_operation(operation["op_id"], OperationResolution.APPLIED, evidence, actor) == resolved
        with pytest.raises(Conflict):
            await service.resolve_operation(operation["op_id"], OperationResolution.NOT_APPLIED, evidence, actor)
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            inspection = await runtime.inspect(run_id, actor)
            assert inspection.run.status.value == "needs_reconciliation"
            assert [op.op_id for op in inspection.operations] == [resolved.op_id]
            assert len(inspection.attempts) == 1 and len(inspection.approvals) == 1
            await runtime.resume(run_id, actor)
            [lease] = await runtime.claim("operator-resumed", 1)
            await runtime.execute(lease)

    runtime_db.run(go)
    assert rig.result(run_id).status.value == "completed"
    assert destination.effect_count() == 1
    events = [event for event in rig.events(run_id) if event["type"] == "operation.resolved"]
    assert len(events) == 1 and "evidence" not in events[0]["payload"]
    after = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert after == [row for row in before if row["purpose"] == "tool"]


@pytest.mark.parametrize("resolution", list(OperationResolution))
def test_concurrent_resolution_and_resource_release(runtime_db, monkeypatch, resolution):
    from sqlalchemy.exc import IntegrityError
    rig, destination, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)
    clone = {**operation, "op_id": operation["op_id"] + "-probe", "tool_call_id": "other-call", "status": "admitted"}

    async def available(engine):
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                await connection.execute(insert(tables.operations).values(**clone))
            finally:
                await transaction.rollback()

    with pytest.raises(IntegrityError):
        runtime_db.run(available)

    async def go(engine):
        service = queue(engine, rig, actor)
        assert [op.op_id for op in await service.list_unknown(actor)] == [operation["op_id"]]
        left, right = await asyncio.gather(*[service.resolve_operation(
            operation["op_id"], resolution, {"ticket": "race"}, actor) for _ in range(2)])
        assert left == right
        assert await service.list_unknown(actor) == ()
        await available(engine)
    runtime_db.run(go)
    assert destination.effect_count() == 1
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.resolved"]) == 1


@pytest.mark.parametrize("fault", ["rollback", "lost_ack"])
def test_resolution_atomic_commit_and_lost_ack(runtime_db, monkeypatch, fault):
    rig, destination, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)
    original = SqlUnitOfWork.__aexit__
    hit = []

    async def exit(uow, kind, error, tb):
        row = None
        if kind is None and not hit:
            row = (await uow.session.execute(select(tables.operations.c.op_id).where(
                tables.operations.c.op_id == operation["op_id"], tables.operations.c.status == "resolved"))).first()
        if row:
            hit.append(True)
            if fault == "rollback":
                error = RuntimeError("resolution rollback")
                await original(uow, type(error), error, error.__traceback__)
                raise error
        value = await original(uow, kind, error, tb)
        if row:
            raise StateUnavailable(commit_unknown=True)
        return value
    monkeypatch.setattr(SqlUnitOfWork, "__aexit__", exit)

    async def go(engine):
        with pytest.raises(RuntimeError if fault == "rollback" else StateUnavailable):
            await queue(engine, rig, actor).resolve_operation(operation["op_id"], OperationResolution.APPLIED, "ticket", actor)
    runtime_db.run(go)
    assert hit
    [stored] = runtime_db.rows("operations", "op_id=:o", {"o": operation["op_id"]})
    assert stored["status"] == ("unknown" if fault == "rollback" else "resolved")
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.resolved"]) == (0 if fault == "rollback" else 1)
    assert rig.result(run_id).status.value == "needs_reconciliation" and destination.effect_count() == 1


@pytest.mark.parametrize("lost_ack", [False, True], ids=["acknowledged", "lost_ack"])
@pytest.mark.parametrize("number", [1e20, -0.0, 1e-9, 1.0, 42],
                         ids=["expanded", "negative_zero", "small_fraction", "integral_float", "integer"])
def test_numeric_jsonb_resolution_retries_keep_the_committed_evidence(runtime_db, monkeypatch, number, lost_ack):
    """Identical operator retries survive JSONB numeric formatting and lost COMMIT ACKs."""
    rig, destination, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)
    evidence = {"ticket": "numeric-retry", "nested": [{"n": number}]}
    reservations = runtime_db.rows("reservations", "run_id=:r", {"r": run_id})
    original = SqlUnitOfWork.__aexit__
    committed = []

    async def lose_ack(uow, kind, error, tb):
        row = None
        if kind is None and not committed:
            row = (await uow.session.execute(select(tables.operations.c.op_id).where(
                tables.operations.c.op_id == operation["op_id"], tables.operations.c.status == "resolved"))).first()
        result = await original(uow, kind, error, tb)
        if row:
            committed.append(row[0])
            raise StateUnavailable(commit_unknown=True)
        return result

    async def resolve(engine):
        return await queue(engine, rig, actor).resolve_operation(
            operation["op_id"], OperationResolution.APPLIED, evidence, actor)

    if lost_ack:
        monkeypatch.setattr(SqlUnitOfWork, "__aexit__", lose_ack)
        with pytest.raises(StateUnavailable) as refused:
            runtime_db.run(resolve)
        assert refused.value.commit_unknown and committed == [operation["op_id"]]
        monkeypatch.setattr(SqlUnitOfWork, "__aexit__", original)
    else:
        runtime_db.run(resolve)
    before = runtime_db.rows("operations", "op_id=:o", {"o": operation["op_id"]})
    events = rig.events(run_id)
    assert before[0]["status"] == "resolved" and before[0]["evidence"] == evidence
    retried = runtime_db.run(resolve)
    assert retried.op_id == operation["op_id"]
    assert retried.model_dump(mode="json")["evidence"] == before[0]["evidence"]
    assert runtime_db.rows("operations", "op_id=:o", {"o": operation["op_id"]}) == before
    assert rig.events(run_id) == events
    assert len([event for event in events if event["type"] == "operation.resolved"]) == 1
    assert runtime_db.rows("reservations", "run_id=:r", {"r": run_id}) == reservations
    assert rig.result(run_id).status.value == "needs_reconciliation" and destination.effect_count() == 1


@pytest.mark.parametrize("original,changed", [
    ({"n": 1}, {"n": True}), ({"n": False}, {"n": 0}), ([1], [True]), (1, True), (False, 0),
    ({"n": 1e20}, {"n": 1e20 + 32768}), ({"n": -0.0}, {"n": 1.0}),
], ids=["nested_true", "nested_false", "array_bool", "scalar_true", "scalar_false", "different_large", "different_zero"])
def test_resolution_retry_refuses_boolean_numeric_and_changed_number_evidence(runtime_db, monkeypatch, original, changed):
    from agentogami.contracts import ConflictKind
    rig, destination, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)

    async def resolve(engine, evidence):
        return await queue(engine, rig, actor).resolve_operation(
            operation["op_id"], OperationResolution.APPLIED, evidence, actor)

    runtime_db.run(lambda engine: resolve(engine, original))
    before = runtime_db.rows("operations", "op_id=:o", {"o": operation["op_id"]})
    events = rig.events(run_id)
    with pytest.raises(Conflict) as refused:
        runtime_db.run(lambda engine: resolve(engine, changed))
    assert refused.value.kind is ConflictKind.RESOLVE_FIRST
    assert runtime_db.rows("operations", "op_id=:o", {"o": operation["op_id"]}) == before
    assert rig.events(run_id) == events and destination.effect_count() == 1


@pytest.mark.parametrize("change", ["revoked", "missing", "foreign", "wrong_kind", "outage", "oversized", "admitted"])
def test_resolution_refuses_without_mutation(runtime_db, monkeypatch, change):
    rig, destination, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)
    expected = NotFound
    current, evidence = actor, "ticket"
    if change == "revoked":
        current = actor.model_copy(update={"scopes": frozenset()})
    elif change == "foreign":
        actor = actor.model_copy(update={"tenant_id": "foreign"})
        current = actor
    elif change == "wrong_kind":
        current = actor.model_copy(update={"kind": "service"})
    elif change == "oversized":
        evidence, expected = "x" * 65536, ValueError
    elif change == "admitted":
        expected = Conflict
        async def admit(engine):
            async with engine.begin() as conn:
                await conn.execute(update(tables.operations).where(tables.operations.c.op_id == operation["op_id"])
                                   .values(status="admitted"))
        runtime_db.run(admit)
    before = runtime_db.rows("operations", "run_id=:r", {"r": run_id})

    class Authority:
        async def current(self, *args):
            if change == "outage":
                raise OSError("identity unavailable")
            return None if change == "missing" else CurrentIdentity(current, frozenset())

    async def go(engine):
        service = OperatorQueue(SqlUnitOfWorkFactory(engine), Authority(), clock=rig.clock)
        with pytest.raises(expected):
            await service.resolve_operation(operation["op_id"], OperationResolution.APPLIED, evidence, actor)
    runtime_db.run(go)
    assert runtime_db.rows("operations", "run_id=:r", {"r": run_id}) == before
    assert not [e for e in rig.events(run_id) if e["type"] == "operation.resolved"]
    assert destination.effect_count() == 1


def test_resume_waits_for_every_operation_and_cancel_stays_cancelled(runtime_db, monkeypatch):
    rig, _, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)
    other = {**operation, "op_id": operation["op_id"] + "-other", "tool_call_id": "other-call",
             "resource_key": "other-resource", "status": "admitted"}

    async def go(engine):
        async with engine.begin() as conn:
            await conn.execute(insert(tables.operations).values(**other))
        service = queue(engine, rig, actor)
        await service.resolve_operation(operation["op_id"], OperationResolution.APPLIED, "ticket", actor)
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            with pytest.raises(Conflict):
                await runtime.resume(run_id, actor)
            # Cancellation terminal behaviour is also required after all operations close.
            async with engine.begin() as conn:
                await conn.execute(update(tables.operations).where(tables.operations.c.op_id == other["op_id"])
                                   .values(status="unknown"))
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == run_id)
                                   .values(status="cancelled", cancel_requested=True))
            await service.resolve_operation(other["op_id"], OperationResolution.COMPENSATED, "ticket", actor)
            with pytest.raises(Conflict):
                await runtime.resume(run_id, actor)
    runtime_db.run(go)
    assert rig.result(run_id).status.value == "cancelled"


def test_cli_reconcile_lists_resolves_and_inspects(runtime_db, monkeypatch, tmp_path, capsys):
    import shutil
    from agentogami.hosts.cli import main
    from sqlalchemy.engine import make_url
    rig, destination, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)
    example = Path(__file__).resolve().parents[3] / "examples" / "assist_minimal"
    # The CLI loads only the real client/deploy configuration, never a model.
    client = Path(shutil.copytree(example, tmp_path / "client", ignore=shutil.ignore_patterns("__pycache__", "*.pyc")))
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ROOT", str(client))
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", rig.client_id)
    monkeypatch.setenv("AGENTOGAMI_DATABASE_URL", make_url(runtime_db.schema.url).render_as_string(hide_password=False))
    flags = ["--tenant", actor.tenant_id, "--json"]
    assert main(["reconcile", *flags]) == 0
    assert [op["op_id"] for op in json.loads(capsys.readouterr().out)] == [operation["op_id"]]
    assert main(["reconcile", operation["op_id"], "--resolution", "applied", "--evidence", '{"ticket":"cli"}', *flags]) == 0
    assert json.loads(capsys.readouterr().out)["resolved_by"] == "cli"
    assert main(["inspect", run_id, *flags]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["operations"][0]["resolution"] == "applied"
    assert len(view["attempts"]) == len(view["approvals"]) == 1
    assert destination.effect_count() == 1


def test_resolution_rechecks_authority_after_queued_run_lock(runtime_db, monkeypatch):
    from runtime_harness import wait_until_one_waits_on_a_lock
    rig, _, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)
    tag = "resolution-" + operation["op_id"][:12]

    class Authority:
        revoked = False
        async def current(self, *args):
            return CurrentIdentity(actor.model_copy(update={"scopes": frozenset()}) if self.revoked else actor, frozenset())
    authority = Authority()

    async def go(engine):
        worker = runtime_db.engine(application_name=tag)
        try:
            async with engine.connect() as connection:
                transaction = await connection.begin()
                await connection.execute(select(tables.runs.c.run_id).where(tables.runs.c.run_id == run_id).with_for_update())
                task = asyncio.create_task(OperatorQueue(SqlUnitOfWorkFactory(worker), authority, clock=rig.clock)
                    .resolve_operation(operation["op_id"], OperationResolution.APPLIED, "ticket", actor))
                try:
                    await wait_until_one_waits_on_a_lock(engine, tag)
                    authority.revoked = True
                finally:
                    await transaction.rollback()
                with pytest.raises(NotFound):
                    await asyncio.wait_for(task, 5)
        finally:
            await worker.dispose()
    runtime_db.run(go)
    [stored] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert stored == operation
    assert not [e for e in rig.events(run_id) if e["type"] == "operation.resolved"]


def test_concurrent_conflicting_resolutions_preserve_first_evidence(runtime_db, monkeypatch):
    rig, destination, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)

    async def go(engine):
        service = queue(engine, rig, actor)
        results = await asyncio.gather(
            service.resolve_operation(operation["op_id"], OperationResolution.APPLIED, "first", actor),
            service.resolve_operation(operation["op_id"], OperationResolution.NOT_APPLIED, "second", actor),
            return_exceptions=True)
        assert sum(isinstance(result, Conflict) for result in results) == 1
        return next(result for result in results if not isinstance(result, Exception))
    winner = runtime_db.run(go)
    [stored] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert stored["resolution"] == winner.resolution.value and stored["evidence"] == winner.evidence
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.resolved"]) == 1
    assert destination.effect_count() == 1


def test_operator_resolution_event_never_accepts_evidence_or_actor():
    from agentogami.kernel.events.registry import validate_payload
    from agentogami.contracts import EventType
    from pydantic import ValidationError
    for field in ("evidence", "resolved_by", "args"):
        with pytest.raises(ValidationError):
            validate_payload(EventType.OPERATION_RESOLVED, {"resolution": "applied", field: "private"})


def test_resolution_persists_the_bounded_evidence_snapshot(runtime_db, monkeypatch):
    from agentogami.kernel.dispatch import resolution as module
    rig, _, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)
    evidence = {"ticket": "checked"}
    original = module.transition_operation

    async def at_write(*args, **kwargs):
        # Caller-owned JSON can change across the write await. The checked bytes
        # must be what is stored, even when the caller mutates that same object.
        evidence["ticket"] = "x" * 65536
        return await original(*args, **kwargs)
    monkeypatch.setattr(module, "transition_operation", at_write)

    async def go(engine):
        return await queue(engine, rig, actor).resolve_operation(
            operation["op_id"], OperationResolution.APPLIED, evidence, actor)
    resolved = runtime_db.run(go)
    assert resolved.evidence == {"ticket": "checked"}


@pytest.mark.parametrize("note", [r"literal \u0000", "actual \x00"])
def test_resolution_distinguishes_literal_escapes_from_nul(runtime_db, monkeypatch, note):
    rig, _, run_id, operation, actor = unknown_run(runtime_db, monkeypatch)
    async def go(engine):
        call = queue(engine, rig, actor).resolve_operation(operation["op_id"], OperationResolution.APPLIED, note, actor)
        if "\x00" in note:
            with pytest.raises(ValueError):
                await call
        else:
            assert (await call).evidence == note
    runtime_db.run(go)


@pytest.mark.parametrize("resolution,said", [(OperationResolution.APPLIED, "applied"),
                                             (OperationResolution.NOT_APPLIED, "not applied"),
                                             (OperationResolution.COMPENSATED, "compensated")])
def test_the_model_is_told_the_operators_resolution(runtime_db, monkeypatch, resolution, said):
    """Review H2-06 (design 7.5 "resolved: ... return the stored result"; 8.5; 8.6 history repair): the worker
    died inside the write, so its call has no stored result and the operation is `unknown`. After the operator's
    resolution the resumed run replays the call: the model read the unknown outcome's receipt and never learned what
    the operator recorded. It is told the resolution, never the operator's evidence."""
    from execute_harness import SimulatedCrash
    from test_runtime_recover import EXPIRED, scanner, tool_results

    destination = FakeConnector("WRITE_UNSAFE")

    async def body(action, context):
        await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        raise SimulatedCrash("the worker dies inside the write")

    rig, _ = write_rig(runtime_db, monkeypatch, body=body, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    with pytest.raises(SimulatedCrash):
        resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    actor = rig.principal().model_copy(update={"subject_id": "operator", "scopes": frozenset({"operator"})})

    async def go(engine):
        rig.clock.advance(EXPIRED)
        await scanner(engine, rig.client_id, rig.clock).recover(run_id)
        [unknown] = await queue(engine, rig, actor).list_unknown(actor)
        assert unknown.op_id == operation["op_id"]
        await queue(engine, rig, actor).resolve_operation(
            operation["op_id"], resolution, {"ticket": "evidence-ops-15"}, actor)
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, actor)
            [lease] = await runtime.claim("operator-resumed", 1)
            await runtime.execute(lease)

    runtime_db.run(go)
    assert rig.result(run_id).status.value == "completed"
    last = rig.census.requests[-1].body.decode()
    seen = tool_results(json.loads(last))[operation["tool_call_id"]]
    assert seen == f"An operator recorded this action as {said}; do not repeat it without asking."
    assert "evidence-ops-15" not in last
    assert destination.effect_count() == 1
