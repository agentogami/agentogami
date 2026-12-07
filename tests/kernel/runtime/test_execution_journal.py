"""04.51: durable launch permission, fences and D074 crash outcomes."""
import importlib.util
import asyncio
import httpx
import time
import subprocess
import json
import threading
from pathlib import Path
import sys
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from agentogami.contracts import ExecResult, StateUnavailable, StaleGeneration
from agentogami.kernel.dispatch.admission import Admission
from agentogami.kernel.state import SqlUnitOfWorkFactory
from execution_backend_harness import ExecutionCase

pytestmark = pytest.mark.postgres
def container_name():
    return "agentogami-exec-" + uuid4().hex


def admitted_execution(db, monkeypatch, *, now=None):
    case = ExecutionCase(db, "isolated")
    if now is not None:
        case.rig.clock.now = now
        case.rig.deadline = now + timedelta(hours=1)
    run_id = case.start()
    case.approve(run_id)
    original = Admission.admit
    held = {}

    async def lost(service, deps, prepared, tool, check_live):
        admission = await original(service, deps, prepared, tool, check_live)
        held.update(admission=admission, deps=deps)
        raise StateUnavailable(commit_unknown=True)

    with monkeypatch.context() as fault:
        fault.setattr(Admission, "admit", lost)
        with pytest.raises(StateUnavailable):
            case.resume(run_id)
    assert case.backend.calls == []
    return case, run_id, held


def journal_for(engine, case, held, **changes):
    assert importlib.util.find_spec("agentogami.capabilities.exec") is not None, "04.51 durable execution journal is missing"
    from agentogami.capabilities.exec.journal import ExecutionJournal
    operation = held["admission"].operation
    options = dict(principal=case.rig.principal(), run_id=operation.run_id,
        generation=operation.generation, clock=case.rig.clock) | changes
    return ExecutionJournal(SqlUnitOfWorkFactory(engine), **options)


def launch_request(case, held):
    from agentogami.contracts import ExecRequest
    return ExecRequest(op_id=held["admission"].operation.op_id, image_digest="sha256:" + "0" * 64,
        argv=("report", "immutable"), files=(), scratch_quota_bytes=0, egress_hosts=())


def test_execution_journal_commits_intent_before_launch_and_duplicate_never_grants_permission(runtime_db, monkeypatch):
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)

    async def go(engine):
        journal = journal_for(engine, case, held)
        req, limits = launch_request(case, held), case.binding.limits
        name = container_name()
        ref = await journal.begin(case.rig.principal(), req, limits, name, network_mode="none")
        # A separate committed lookup, not the writer's in-memory object.
        observed = await journal_for(engine, case, held).observe(req.op_id)
        assert observed.state == "begun" and observed.result is None
        assert observed.request == req and observed.limits == limits
        assert observed.container_name == name and observed.network_mode == "none"
        assert observed.deadline == held["admission"].operation.admitted_at + timedelta(seconds=10)
        assert observed.journal_ref == ref
        with pytest.raises(PermissionError, match="already begun"):
            await journal.begin(case.rig.principal(), req, limits, name, network_mode="none")
        assert await journal.result(req.op_id) is None
    runtime_db.run(go)


@pytest.mark.parametrize("crash,expected", [("before", "failed"), ("begun", "unknown"), ("finished", "succeeded")])
def test_execute_crash_outcomes_d074(runtime_db, monkeypatch, tmp_path, crash, expected):
    from test_operation_reconciliation import recovery
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)

    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        if crash != "before":
            ref = await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(), network_mode="none")
            if crash == "finished":
                await journal.finish(case.rig.principal(), execution_result(req, ref))
        async with httpx.AsyncClient(transport=case.rig.census) as client:
            runtime = await case.rig.wired(engine, client, execution=case.binding, authority=case.authority)
            case.rig.clock.advance(31)
            await runtime.recover(run_id)
            recovered = await runtime.result(run_id, case.rig.principal())
            assert importlib.util.find_spec("agentogami.hosts.execution") is not None, "04.51 needs a fenced execution recovery bridge"
            from agentogami.hosts.execution import ExecutionRecovery
            from agentogami.adapters.execution import DockerExecutionBackend
            async def refuse(*args):
                raise AssertionError("recovery never authorizes a new process or reads a new manifest")
            def backend(journal):
                return DockerExecutionBackend(approved_images={req.image_digest: "execution@" + req.image_digest},
                    authorize=refuse, read_blob=refuse, journal=journal, staging_root=tmp_path,
                    manifest_limit_bytes=4096, docker="agentogami-test-unavailable-docker")
            service = recovery(runtime, case.rig)
            service._execution_recovery = ExecutionRecovery(SqlUnitOfWorkFactory(engine),
                fence=runtime._fence_recovered, clock=case.rig.clock, backend=backend)
            unresolved = await service.reconcile_admitted(run_id)
            assert bool(unresolved) is (expected == "unknown")
            assert (await runtime.result(run_id, case.rig.principal())).status == recovered.status
            # A launcher fenced before begin cannot create new durable intent.
            with pytest.raises(StaleGeneration):
                await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(), network_mode="none")
            if crash != "before":
                with pytest.raises(StaleGeneration):
                    await journal.finish(case.rig.principal(), execution_result(req, ref))
    runtime_db.run(go)
    [operation] = case.operations(run_id)
    assert operation["status"] == expected
    [hold] = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert hold["status"] == ("held" if expected == "unknown" else "settled")
    assert case.backend.calls == [] and case.native_calls() == []


def execution_result(req, ref, **changes):
    return ExecResult.model_validate(dict(op_id=req.op_id, exit_code=0, stdout_excerpt="done",
        stderr_excerpt="", timed_out=False, truncated=False, scratch_files=(), journal_ref=ref) | changes)


def test_execution_journal_finish_race_and_lost_ack_preserve_first_terminal_receipt(runtime_db, monkeypatch):
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)

    async def go(engine):
        first, second = journal_for(engine, case, held), journal_for(engine, case, held)
        req = launch_request(case, held)
        ref = await first.begin(case.rig.principal(), req, case.binding.limits, container_name(), network_mode="none")
        good = execution_result(req, ref)
        other = execution_result(req, ref, exit_code=137, stdout_excerpt="", timed_out=True)
        assert callable(getattr(first, "finish", None)), "04.51 needs durable terminal compare-and-set"
        replies = await asyncio.gather(first.finish(case.rig.principal(), good),
            second.finish(case.rig.principal(), other), return_exceptions=True)
        assert sum(isinstance(item, PermissionError) for item in replies) == 1
        winner = await first.result(req.op_id)
        assert winner in (good, other)
        # Simulate a lost acknowledgement after the real committed write.
        async def lost_ack():
            await first.finish(case.rig.principal(), winner)
            raise StateUnavailable(commit_unknown=True)
        with pytest.raises(StateUnavailable):
            await lost_ack()
        assert await second.result(req.op_id) == winner
        assert (await second.observe(req.op_id)).state == "finished"
    runtime_db.run(go)


def test_execution_journal_records_pin_argv_hash_and_no_egress_evidence(runtime_db, monkeypatch):
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(), network_mode="none")
        from agentogami.capabilities.exec.journal import journal as table
        async with journal.units(journal.scope) as uow:
            row = (await uow.session.execute(select(table).where(table.c.op_id == req.op_id))).mappings().one()
        assert {"image_digest", "argv_hash", "egress_used"} <= row.keys(), "journal must retain explicit pin/argv/egress evidence"
        import hashlib, json
        assert row["image_digest"] == req.image_digest and row["egress_used"] is False
        assert row["argv_hash"] == hashlib.sha256(json.dumps(list(req.argv), separators=(",", ":")).encode()).hexdigest()
    runtime_db.run(go)


def test_execution_journal_expired_worker_lease_cannot_begin(runtime_db, monkeypatch):
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    case.rig.clock.advance(31)
    async def go(engine):
        journal = journal_for(engine, case, held)
        with pytest.raises(StaleGeneration):
            await journal.begin(case.rig.principal(), launch_request(case, held),
                case.binding.limits.model_copy(update={"wall_time_s": 60}), container_name(), network_mode="none")
    runtime_db.run(go)


@pytest.mark.parametrize("corruption", ["request", "result"])
def test_execution_journal_rejects_corrupted_immutable_evidence(runtime_db, monkeypatch, corruption):
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        ref = await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(), network_mode="none")
        result = execution_result(req, ref)
        await journal.finish(case.rig.principal(), result)
        from agentogami.capabilities.exec.journal import journal as table
        value = (req.model_copy(update={"argv": ("different",)}).model_dump(mode="json") if corruption == "request"
            else result.model_copy(update={"stdout_excerpt": "forged"}).model_dump(mode="json"))
        async with engine.begin() as connection:
            await connection.execute(update(table).where(table.c.op_id == req.op_id).values(**{corruption: value}))
        with pytest.raises(PermissionError, match="evidence"):
            await journal.result(req.op_id)
    runtime_db.run(go)


async def recover_journal(engine, case, run_id, held):
    async with httpx.AsyncClient(transport=case.rig.census) as client:
        runtime = await case.rig.wired(engine, client, execution=case.binding, authority=case.authority)
        case.rig.clock.advance(31)
        await runtime.recover(run_id)
        original = journal_for(engine, case, held)
        async with original.units(original.scope) as uow:
            run = await uow.runs.get(run_id)
        return journal_for(engine, case, held, generation=run.generation,
            recovery_fence=runtime._fence_recovered)


def adapter_for(tmp_path, journal, req, principal):
    from agentogami.adapters.execution import DockerExecutionBackend
    async def authorize(request):
        assert request == req
        return principal
    async def refuse(*args):
        raise AssertionError("no manifest I/O expected")
    return DockerExecutionBackend(approved_images={req.image_digest: "execution@" + req.image_digest},
        authorize=authorize, read_blob=refuse, journal=journal, staging_root=tmp_path, manifest_limit_bytes=4096)


def test_execution_journal_backend_launch_consumes_admission_and_queue_time(runtime_db, monkeypatch, tmp_path):
    import agentogami.adapters.execution as execution
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    case.rig.clock.advance(7)
    launched = []
    def transport(argv, limits, **options):
        launched.append(options["deadline"] - time.monotonic())
        return 0, b"done", b"", False, False
    monkeypatch.setattr(execution, "_check_configuration", lambda *args: None)
    monkeypatch.setattr(execution, "_execute", transport)
    monkeypatch.setattr(execution, "_remove_container", lambda *args: None)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        result = await adapter_for(tmp_path, journal, req, case.rig.principal()).run(req, case.binding.limits)
        assert result.exit_code == 0
        assert len(launched) == 1 and 0 < launched[0] <= 3, "launch must use the durable original deadline"
    runtime_db.run(go)


@pytest.mark.parametrize('authority_kind', ['task_scope', 'exact_approval'])
def test_execution_journal_carries_applicable_authority_expiry_to_queue(runtime_db, monkeypatch, authority_kind):
    """F1 synthetic admitted-record contract, no native launch or scope grant.

    Existing host authority distinguishes unasked scope execution from an exact
    per-call approval. Here only the resulting durable time bound is exercised.
    """
    from agentogami.kernel.state import tables
    case, _, held = admitted_execution(runtime_db, monkeypatch)
    operation = held['admission'].operation
    now = case.rig.clock()
    expiry = now + timedelta(seconds=3)
    # An exact fresh approval supplies its own expiry; an expired blanket scope
    # cannot supply authority. This matches TaskExecutionAuthority.check's branches.
    scope_expiry = expiry if authority_kind == 'task_scope' else now - timedelta(seconds=1)

    async def go(engine):
        facts = {**dict(operation.preconditions), 'execution_scope': {'expires_at': scope_expiry.isoformat()}}
        async with engine.begin() as connection:
            await connection.execute(update(tables.operations).where(tables.operations.c.op_id == operation.op_id)
                .values(preconditions=facts, approval_id=None if authority_kind == 'task_scope' else operation.approval_id))
            if authority_kind == 'exact_approval':
                await connection.execute(update(tables.approvals).where(
                    tables.approvals.c.approval_id == operation.approval_id).values(expires_at=expiry))
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(), network_mode='none')
        observed = await journal.observe(req.op_id)
        assert observed.deadline == expiry
        assert await journal.launch_remaining(req.op_id) == 3.0
        case.rig.clock.advance(4)
        assert await journal.launch_remaining(req.op_id) == 0.0
        assert (await journal.observe(req.op_id)).state == 'begun'
        assert await journal.result(req.op_id) is None
    runtime_db.run(go)


def test_execution_journal_lost_finish_ack_reaps_only_owned_stopped_container(runtime_db, monkeypatch, tmp_path):
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    removed = []
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        ref = await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(), network_mode="none")
        result = execution_result(req, ref)
        async def lost_ack():
            await journal.finish(case.rig.principal(), result)
            raise StateUnavailable(commit_unknown=True)
        with pytest.raises(StateUnavailable):
            await lost_ack()
        recovering = await recover_journal(engine, case, run_id, held)
        observed = await recovering.observe(req.op_id)
        identity = "b" * 64
        def docker(argv, **kwargs):
            if argv[1] == "inspect":
                payload = dict(id=identity, running=False, status="exited", exit=0, network="none",
                    image="execution@" + req.image_digest, fingerprint=observed.fingerprint)
                return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")
            assert argv[1:3] == ["rm", "--force"]
            removed.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        with monkeypatch.context() as transport:
            transport.setattr(subprocess, "run", docker)
            state, found = await adapter_for(tmp_path, recovering, req, case.rig.principal())._recover(req.op_id)
        assert found == result and state == "finished"
        assert removed == [identity], "acknowledged durable finish must reap its stopped container by verified ID"
    runtime_db.run(go)


def test_execution_journal_competing_reaper_reads_the_winning_receipt(runtime_db, monkeypatch, tmp_path):
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        ref = await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(), network_mode="none")
        recovering = await recover_journal(engine, case, run_id, held)
        result = execution_result(req, ref)
        inspecting, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        def docker(argv, **kwargs):
            assert argv[1] == "inspect"
            loop.call_soon_threadsafe(inspecting.set)
            assert release.wait(10)
            return subprocess.CompletedProcess(argv, 1, b"", b"No such container")
        with monkeypatch.context() as transport:
            transport.setattr(subprocess, "run", docker)
            task = asyncio.create_task(adapter_for(tmp_path, recovering, req, case.rig.principal())._recover(req.op_id))
            try:
                await asyncio.wait_for(inspecting.wait(), 10)
                await recovering.finish(case.rig.principal(), result)
            finally:
                release.set()
            state, found = await task
        assert found == result and state == "finished", "a reaper must retain the competing durable winner"
    runtime_db.run(go)


@pytest.mark.parametrize("checkpoint", ["before", "after"])
def test_execution_journal_abrupt_worker_exit_at_begun_commit(runtime_db, monkeypatch, checkpoint):
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    req = launch_request(case, held)
    payload = dict(url=runtime_db.schema.url.render_as_string(hide_password=False),
        principal=case.rig.principal().model_dump(mode="json"), run_id=run_id,
        generation=held["admission"].operation.generation, now=case.rig.clock().isoformat(),
        request=req.model_dump(mode="json"), limits=case.binding.limits.model_dump(mode="json"),
        container=container_name(), checkpoint=checkpoint)
    worker = Path(__file__).with_name("execution_journal_worker.py")
    crashed = subprocess.run([sys.executable, "-B", str(worker)], input=json.dumps(payload),
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert crashed.returncode == 86, crashed.stderr
    evidence = json.loads(crashed.stdout)
    assert Path(evidence["origin"]).resolve().is_relative_to(worker.parents[3] / "agentogami")
    async def go(engine):
        journal = await recover_journal(engine, case, run_id, held)
        observed = await journal.recovery_observe(req.op_id)
        assert observed.state == ("absent" if checkpoint == "before" else "begun")
        assert observed.result is None
    runtime_db.run(go)


@pytest.mark.parametrize("identity", ["client_id", "tenant_id", "subject_id"])
def test_execution_journal_cross_scope_cannot_read_or_finish(runtime_db, monkeypatch, identity):
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        ref = await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(), network_mode="none")
        intruder = case.rig.principal().model_copy(update={identity: "other"})
        other = journal_for(engine, case, held, principal=intruder)
        with pytest.raises(PermissionError):
            await other.result(req.op_id)
        with pytest.raises(PermissionError):
            await other.finish(intruder, execution_result(req, ref))
        assert (await journal.observe(req.op_id)).state == "begun"
    runtime_db.run(go)


@pytest.mark.parametrize("nested_status", ["missing", "awaiting_approval", "unknown", "succeeded"])
def test_execution_journal_network_none_never_proves_nested_host_effects_replay_safe(runtime_db, monkeypatch, tmp_path, nested_status):
    from sqlalchemy import insert
    from agentogami.kernel.state import tables
    from agentogami.hosts.execution import ExecutionRecovery
    from test_operation_reconciliation import recovery
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(), network_mode="none")
        # Synthetic bridge-era evidence: 04.56 has not supplied the seal/census
        # or a proof that rerunning the outer script would repeat nested keys.
        # A trusted-side effect exists even though the sandbox had no network.
        from agentogami.testing.fakes import FakeConnector
        destination = FakeConnector("WRITE_IDEMPOTENT")
        await destination.send({"workspace": "revision committed"}, key="nested-key")
        if nested_status != "missing":
            async with engine.begin() as connection:
                row = dict((await connection.execute(select(tables.operations).where(
                    tables.operations.c.op_id == req.op_id))).mappings().one())
                row.update(op_id="nested-" + req.op_id, tool_call_id="nested-call", tool="ws_write",
                    effect="write_idempotent", status=nested_status, resource_key="workspace:" + run_id,
                    idempotency_key="nested-key-" + req.op_id, approval_id=None)
                await connection.execute(insert(tables.operations).values(**row))
        recovering = await recover_journal(engine, case, run_id, held)
        runtime = recovering._recovery_fence.__self__
        service = recovery(runtime, case.rig)
        service._execution_recovery = ExecutionRecovery(journal.units, fence=runtime._fence_recovered,
            clock=case.rig.clock, backend=lambda bound: adapter_for(tmp_path, bound, req, case.rig.principal()))
        def absent(argv, **kwargs):
            assert argv[1] == "inspect"
            return subprocess.CompletedProcess(argv, 1, b"", b"No such container")
        with monkeypatch.context() as transport:
            transport.setattr(subprocess, "run", absent)
            assert req.op_id in await service.reconcile_admitted(run_id)
        assert len(destination.effects) == 1
    runtime_db.run(go)
    operation = next(row for row in case.operations(run_id) if row["effect"] == "execute")
    assert operation["status"] == "unknown" and operation["resolution"] is None
    [hold] = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert hold["status"] == "held"


def test_execution_journal_lost_begin_ack_and_duplicate_never_reach_process(runtime_db, monkeypatch, tmp_path):
    import agentogami.adapters.execution as execution
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    launched = []
    monkeypatch.setattr(execution, "_check_configuration", lambda *args: None)
    def forbidden(*args, **kwargs):
        launched.append(True)
        raise AssertionError("unacknowledged or duplicate begin is not launch permission")
    monkeypatch.setattr(execution, "_execute", forbidden)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        class LostAck:
            def __getattr__(self, name):
                return getattr(journal, name)
            async def begin(self, *args, **kwargs):
                await journal.begin(*args, **kwargs)
                raise StateUnavailable(commit_unknown=True)
        with pytest.raises(StateUnavailable):
            await adapter_for(tmp_path, LostAck(), req, case.rig.principal()).run(req, case.binding.limits)
        with pytest.raises(PermissionError, match="already begun"):
            await adapter_for(tmp_path, journal, req, case.rig.principal()).run(req, case.binding.limits)
        assert launched == [] and (await journal.observe(req.op_id)).state == "begun"
    runtime_db.run(go)


def test_execution_journal_valid_process_output_with_nul_is_durable(runtime_db, monkeypatch, tmp_path):
    import agentogami.adapters.execution as execution
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    monkeypatch.setattr(execution, "_check_configuration", lambda *args: None)
    monkeypatch.setattr(execution, "_execute", lambda *args, **kwargs: (0, b"\x00done", b"note\x00", False, False))
    monkeypatch.setattr(execution, "_remove_container", lambda *args: None)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        result = await adapter_for(tmp_path, journal, req, case.rig.principal()).run(req, case.binding.limits)
        assert result.stdout_excerpt == "done" and result.stderr_excerpt == "note"
        assert await journal.result(req.op_id) == result
    runtime_db.run(go)


@pytest.mark.parametrize("lookup", ["durable", "unavailable", "different"])
def test_execution_journal_lost_finish_ack_uses_only_exact_durable_readback(runtime_db, monkeypatch, tmp_path, lookup):
    import agentogami.adapters.execution as execution
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    launched, finished, removed = [], [], []
    monkeypatch.setattr(execution, "_check_configuration", lambda *args: None)
    def process(*args, **kwargs):
        launched.append(True)
        return 0, b"committed", b"", False, False
    monkeypatch.setattr(execution, "_execute", process)
    monkeypatch.setattr(execution, "_remove_container", lambda *args: removed.append(True))
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        class LostAck:
            def __getattr__(self, name):
                return getattr(journal, name)
            async def finish(self, *args, **kwargs):
                finished.append(True)
                await journal.finish(*args, **kwargs)
                raise StateUnavailable(commit_unknown=True)
            async def result(self, op_id):
                if lookup == "unavailable":
                    raise StateUnavailable(commit_unknown=False)
                found = await journal.result(op_id)
                return found.model_copy(update={"stdout_excerpt": "different"}) if lookup == "different" else found
        backend = adapter_for(tmp_path, LostAck(), req, case.rig.principal())
        if lookup == "durable":
            assert await backend.run(req, case.binding.limits) == await journal.result(req.op_id)
        else:
            with pytest.raises(StateUnavailable):
                await backend.run(req, case.binding.limits)
        assert launched == [True] and finished == [True]
        assert removed == ([True] if lookup == "durable" else [])
        assert (await journal.observe(req.op_id)).state == "finished"
    runtime_db.run(go)


@pytest.mark.parametrize("fault", ["absent", "unavailable", "collision", "network", "malformed_id"])
def test_execution_journal_recovery_refuses_unverified_container_identity(runtime_db, monkeypatch, tmp_path, fault):
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        await journal.begin(case.rig.principal(), req, case.binding.limits, container_name(), network_mode="none")
        recovering = await recover_journal(engine, case, run_id, held)
        observed = await recovering.observe(req.op_id)
        commands = []
        def docker(argv, **kwargs):
            commands.append(argv)
            assert argv[1] == "inspect", "unverified container must never be signalled, removed or relaunched"
            if fault == "unavailable":
                raise OSError("simulated daemon transport loss")
            if fault == "absent":
                return subprocess.CompletedProcess(argv, 1, b"", b"No such container")
            payload = dict(id=None if fault == "malformed_id" else "c" * 64,
                running=True, status="running", exit=0, image="execution@" + req.image_digest,
                fingerprint="different" if fault == "collision" else observed.fingerprint,
                network="bridge" if fault == "network" else "none")
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")
        with monkeypatch.context() as transport:
            transport.setattr(subprocess, "run", docker)
            state, result = await adapter_for(tmp_path, recovering, req, case.rig.principal())._recover(req.op_id)
        assert state == "unknown" and result is None and len(commands) == 1
        assert (await recovering.observe(req.op_id)).state == "begun"
    runtime_db.run(go)


def test_execution_journal_paused_launcher_after_begun_cannot_be_resolved_not_applied(runtime_db, monkeypatch, tmp_path):
    import agentogami.adapters.execution as execution
    from agentogami.hosts.execution import ExecutionRecovery
    from test_operation_reconciliation import recovery
    case, run_id, held = admitted_execution(runtime_db, monkeypatch)
    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held)
        paused, release = asyncio.Event(), threading.Event()
        effects = []
        loop = asyncio.get_running_loop()
        def launcher(argv, limits, **options):
            # The physical boundary is paused after its final pre-Popen check.
            # Recovery cannot assume it is quiescent simply because inspect is absent.
            loop.call_soon_threadsafe(paused.set)
            assert release.wait(20)
            effects.append("old launcher created container after recovery observation")
            return 0, b"late result", b"", False, False
        def absent(argv, **kwargs):
            assert argv[1] == "inspect"
            return subprocess.CompletedProcess(argv, 1, b"", b"No such container")
        with monkeypatch.context() as transport:
            transport.setattr(execution, "_check_configuration", lambda *args: None)
            transport.setattr(execution, "_execute", launcher)
            transport.setattr(subprocess, "run", absent)
            old = asyncio.create_task(adapter_for(tmp_path, journal, req, case.rig.principal()).run(req, case.binding.limits))
            try:
                await asyncio.wait_for(paused.wait(), 10)
                recovering = await recover_journal(engine, case, run_id, held)
                runtime = recovering._recovery_fence.__self__
                service = recovery(runtime, case.rig)
                service._execution_recovery = ExecutionRecovery(journal.units, fence=runtime._fence_recovered,
                    clock=case.rig.clock, backend=lambda bound: adapter_for(tmp_path, bound, req, case.rig.principal()))
                assert req.op_id in await service.reconcile_admitted(run_id)
                assert effects == []
            finally:
                release.set()
            with pytest.raises(StaleGeneration):
                await old
        assert len(effects) == 1
        assert (await journal.observe(req.op_id)).state == "begun"
    runtime_db.run(go)
    assert case.operations(run_id)[0]["status"] == "unknown"
    [hold] = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert hold["status"] == "held"
