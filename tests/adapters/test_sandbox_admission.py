"""05.74 gap: per-process sandbox admission (global cap, per-tenant cap, bounded FIFO queue).

Docker is faked at its three seams (`_check_configuration`, `_execute`, `_remove_container`); everything
else in `DockerExecutionBackend.run` is the real code, so staging, the journal and the deadline arithmetic
are exercised. "A container started" means the fake `_execute` was entered."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest

from agentogami.contracts import ExecLimits, ExecRequest, ExecutionBusy, Principal
from agentogami.testing.db import run_async

DIGEST = "sha256:" + "a" * 64
IMAGE = "registry.example/execution@" + DIGEST
ONE_PER_TENANT = dict(max_active_runs=8, max_tenant_active_runs=1, max_queued_runs=16)


def principal(tenant):
    return Principal(client_id="client", tenant_id=tenant, subject_id="person", kind="user", scopes=frozenset())


def request(op):
    return ExecRequest.model_validate({"op_id": op, "image_digest": DIGEST, "argv": ["python", "-c", "pass"],
        "files": [], "scratch_quota_bytes": 5 * 1024 * 1024, "egress_hosts": []})


def limits(wall):
    return ExecLimits(cpus=1.0, memory_bytes=64 * 1024 * 1024, max_processes=24, wall_time_s=wall, output_bytes=4096)


async def until(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < end, "condition never became true"
        await asyncio.sleep(0.005)


class Rig:
    """A backend over a fake Docker. A run blocks inside `_execute` while its op is held."""

    def __init__(self, tmp_path, monkeypatch, **caps):
        from agentogami.adapters import execution
        from agentogami.adapters.sandbox_admission import SandboxAdmission
        self.tmp_path = tmp_path
        self.lock = threading.Lock()
        self.started, self.begun, self.deadlines = [], [], {}
        self.active = self.max_active = 0
        self.held, self.tenant_of, self.names, self.failing = {}, {}, {}, set()
        self.begin_fails = set()
        self.admission = SandboxAdmission(**caps)
        monkeypatch.setattr(execution, "_check_configuration", lambda *args: None)
        monkeypatch.setattr(execution, "_remove_container", lambda *args: None)
        monkeypatch.setattr(execution, "_execute", self.execute)
        self.backend = execution.DockerExecutionBackend(approved_images={DIGEST: IMAGE}, authorize=self.authorize,
            read_blob=self.authorize, journal=self, staging_root=tmp_path, manifest_limit_bytes=4096,
            admission=self.admission)

    async def authorize(self, req):
        return principal(self.tenant_of[req.op_id])

    async def begin(self, who, req, run_limits, container_name, *, network_mode, **evidence):
        if req.op_id in self.begin_fails:
            raise RuntimeError("journal unavailable")
        self.begun.append(req.op_id)
        self.names[container_name] = req.op_id
        return "ref-" + req.op_id

    async def finish(self, who, result):
        pass

    async def result(self, op_id):
        return None

    def execute(self, argv, run_limits, *, name, docker, stop, cancelled, deadline, capture=None):
        op = self.names[name]
        with self.lock:
            self.started.append(op)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.deadlines[op] = deadline
        try:
            gate = self.held.get(op)
            while gate is not None and not gate.is_set() and not stop.is_set():
                stop.wait(0.005)
            if op in self.failing:
                raise RuntimeError("container failed")
            return (137 if stop.is_set() else 0), b"", b"", False, False
        finally:
            with self.lock:
                self.active -= 1

    def hold(self, *ops):
        for op in ops:
            self.held[op] = threading.Event()

    def let_go(self, *ops):
        for op in ops:
            self.held[op].set()

    def run(self, op, tenant, wall=10.0):
        self.tenant_of[op] = tenant
        return self.backend.run(request(op), limits(wall))

    def state(self):
        return self.admission.snapshot()


def drive(tmp_path, monkeypatch, body, **caps):
    """Runs `body(rig)` on a loop, then lets every held op go so no worker thread outlives the test."""
    rig = Rig(tmp_path, monkeypatch, **caps)
    async def go():
        try:
            await body(rig)
        finally:
            for gate in rig.held.values():
                gate.set()
    run_async(go())


def test_per_tenant_cap_holds_and_waiters_start_in_arrival_order(tmp_path, monkeypatch):
    async def body(rig):
        rig.hold("a1", "a2", "a3")
        tasks = []
        for number, op in enumerate(("a1", "a2", "a3")):
            tasks.append(asyncio.create_task(rig.run(op, "ta")))
            await until(lambda: rig.state()["active"] + rig.state()["queued"] == number + 1)
        await until(lambda: rig.started == ["a1"])
        await asyncio.sleep(0.1)
        assert rig.started == ["a1"] and rig.state()["queued"] == 2
        rig.let_go("a1")
        await until(lambda: rig.started == ["a1", "a2"])
        rig.let_go("a2")
        await until(lambda: rig.started == ["a1", "a2", "a3"])
        rig.let_go("a3")
        assert [r.exit_code for r in await asyncio.gather(*tasks)] == [0, 0, 0]
        assert rig.max_active == 1 and rig.state()["active"] == 0
    drive(tmp_path, monkeypatch, body, **ONE_PER_TENANT)


def test_global_cap_holds_across_tenants(tmp_path, monkeypatch):
    async def body(rig):
        rig.hold("a1", "b1", "c1")
        tasks = [asyncio.create_task(rig.run(op, tenant)) for op, tenant in (("a1", "ta"), ("b1", "tb"), ("c1", "tc"))]
        await until(lambda: rig.state()["active"] == 2 and rig.state()["queued"] == 1)
        await asyncio.sleep(0.1)
        assert len(rig.started) == 2
        first = rig.started[0]
        rig.let_go(first)
        await until(lambda: len(rig.started) == 3)
        rig.let_go(*[op for op in ("a1", "b1", "c1") if op != first])
        await asyncio.gather(*tasks)
        assert rig.max_active == 2 and rig.state()["active"] == 0
    drive(tmp_path, monkeypatch, body, max_active_runs=2, max_tenant_active_runs=2, max_queued_runs=16)


def test_a_full_queue_is_refused_by_name_before_anything_is_staged_or_started(tmp_path, monkeypatch):
    from agentogami.adapters.sandbox_admission import SandboxAdmissionRefused
    async def body(rig):
        rig.hold("a1")
        first = asyncio.create_task(rig.run("a1", "ta"))
        await until(lambda: rig.started == ["a1"])
        second = asyncio.create_task(rig.run("a2", "ta"))
        await until(lambda: rig.state()["queued"] == 1)
        staged = sorted(path.name for path in rig.tmp_path.iterdir())
        with pytest.raises(SandboxAdmissionRefused) as refused:
            await asyncio.wait_for(rig.run("a3", "tb"), 2)
        assert refused.value.code == "queue_full" and refused.value.retryable is True
        assert isinstance(refused.value, ExecutionBusy)  # dispatch reports a failure with no effect for this class
        assert rig.begun == ["a1"] and rig.started == ["a1"]
        # only the running call is staged: the queued one and the refused one hold no directory
        assert sorted(path.name for path in rig.tmp_path.iterdir()) == staged and len(staged) == 1
        rig.let_go("a1")
        await asyncio.gather(first, second)
        assert list(rig.tmp_path.iterdir()) == []
    drive(tmp_path, monkeypatch, body, max_active_runs=1, max_tenant_active_runs=1, max_queued_runs=1)


def test_a_queued_wait_ends_at_half_the_wall_time_and_is_refused_with_no_effect(tmp_path, monkeypatch):
    from agentogami.adapters.sandbox_admission import SandboxAdmissionRefused
    async def body(rig):
        rig.hold("a1")
        first = asyncio.create_task(rig.run("a1", "ta"))
        await until(lambda: rig.started == ["a1"])
        began = time.monotonic()
        with pytest.raises(SandboxAdmissionRefused, match="execution deadline expired while queued") as refused:
            await rig.run("a2", "ta", wall=2.0)
        # half of 2 s: the clean refusal comes before dispatch's own timeout at the full bound
        assert 0.9 <= time.monotonic() - began < 1.6
        assert refused.value.code == "queue_timeout" and isinstance(refused.value, ExecutionBusy)
        assert rig.begun == ["a1"] and rig.started == ["a1"] and rig.state()["queued"] == 0
        rig.let_go("a1")
        await first
        # the abandoned wait left neither a slot nor a queue place behind
        assert (await asyncio.wait_for(rig.run("a3", "ta"), 2)).exit_code == 0
    drive(tmp_path, monkeypatch, body, **ONE_PER_TENANT)


def test_a_place_granted_after_the_wait_budget_ended_is_given_back_and_nothing_is_staged(tmp_path, monkeypatch):
    """The probe from the review: the place is handed over in the turn the budget ends. It must not stage files
    or commit a journal intent for a run with no time left. The controller's clock is shifted past the deadline
    while the waiter is queued, so the grant lands after it (the loop's own clock, and the run's, are untouched)."""
    from agentogami.adapters import sandbox_admission
    from agentogami.adapters.sandbox_admission import SandboxAdmissionRefused
    skew = [0.0]
    monkeypatch.setattr(sandbox_admission, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + skew[0]))
    async def body(rig):
        rig.hold("a1")
        first = asyncio.create_task(rig.run("a1", "ta"))
        await until(lambda: rig.started == ["a1"])
        second = asyncio.create_task(rig.run("a2", "ta", wall=10.0))
        await until(lambda: rig.state()["queued"] == 1)
        skew[0] = 100.0
        rig.let_go("a1")
        with pytest.raises(SandboxAdmissionRefused) as refused:
            await asyncio.wait_for(second, 3)
        await first
        assert refused.value.code == "queue_timeout"
        assert rig.begun == ["a1"] and rig.started == ["a1"]  # no journal intent, no container for a2
        assert list(rig.tmp_path.iterdir()) == [] and rig.state() == {"active": 0, "queued": 0, "tenants": {}}
    drive(tmp_path, monkeypatch, body, **ONE_PER_TENANT)


def test_queue_time_is_spent_from_the_execution_deadline(tmp_path, monkeypatch):
    async def body(rig):
        rig.hold("a1")
        first = asyncio.create_task(rig.run("a1", "ta"))
        await until(lambda: rig.started == ["a1"])
        asked = time.monotonic()
        second = asyncio.create_task(rig.run("a2", "ta", wall=5.0))
        await until(lambda: rig.state()["queued"] == 1)
        await asyncio.sleep(1.0)
        rig.let_go("a1")
        await asyncio.gather(first, second)
        # without the deduction the deadline is a fresh 5 s from the launch, about 6 s after the ask
        assert rig.deadlines["a2"] < asked + 5.0 + 0.5
    drive(tmp_path, monkeypatch, body, **ONE_PER_TENANT)


@pytest.mark.parametrize("site", ["container", "journal"])
def test_the_lease_is_released_when_a_run_fails(tmp_path, monkeypatch, site):
    async def body(rig):
        (rig.failing if site == "container" else rig.begin_fails).add("a1")
        with pytest.raises(RuntimeError):
            await rig.run("a1", "ta")
        assert rig.state()["active"] == 0
        assert (await asyncio.wait_for(rig.run("a2", "ta"), 2)).exit_code == 0
    drive(tmp_path, monkeypatch, body, **ONE_PER_TENANT)


def test_the_lease_is_released_when_a_running_call_is_cancelled(tmp_path, monkeypatch):
    async def body(rig):
        rig.hold("a1")
        task = asyncio.create_task(rig.run("a1", "ta"))
        await until(lambda: rig.started == ["a1"])
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert rig.state()["active"] == 0
        assert (await asyncio.wait_for(rig.run("a2", "ta"), 2)).exit_code == 0
    drive(tmp_path, monkeypatch, body, **ONE_PER_TENANT)


def test_a_cancelled_queued_call_leaves_the_queue_and_never_starts(tmp_path, monkeypatch):
    async def body(rig):
        rig.hold("a1")
        first = asyncio.create_task(rig.run("a1", "ta"))
        await until(lambda: rig.started == ["a1"])
        queued = asyncio.create_task(rig.run("a2", "ta"))
        await until(lambda: rig.state()["queued"] == 1)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert rig.state() == {"active": 1, "queued": 0, "tenants": {("client", "ta"): 1}}
        rig.let_go("a1")
        await first
        assert rig.started == ["a1"] and rig.begun == ["a1"]
        assert (await asyncio.wait_for(rig.run("a3", "ta"), 2)).exit_code == 0
    drive(tmp_path, monkeypatch, body, **ONE_PER_TENANT)


def test_a_tenant_at_its_cap_does_not_block_another_tenant(tmp_path, monkeypatch):
    async def body(rig):
        rig.hold("a1")
        first = asyncio.create_task(rig.run("a1", "ta"))
        await until(lambda: rig.started == ["a1"])
        waiting = asyncio.create_task(rig.run("a2", "ta"))
        await until(lambda: rig.state()["queued"] == 1)
        # tenant a's waiter is ahead in the queue; tenant b still starts at once
        assert (await asyncio.wait_for(rig.run("b1", "tb"), 2)).exit_code == 0
        assert rig.started == ["a1", "b1"] and rig.state()["queued"] == 1
        rig.let_go("a1")
        await asyncio.gather(first, waiting)
        assert rig.started == ["a1", "b1", "a2"]
    drive(tmp_path, monkeypatch, body, **ONE_PER_TENANT)


def test_a_waiter_blocked_by_its_own_tenant_cap_is_passed_over_when_a_slot_frees(tmp_path, monkeypatch):
    async def body(rig):
        rig.hold("a1", "b1", "c1")
        first = asyncio.create_task(rig.run("a1", "ta"))
        second = asyncio.create_task(rig.run("b1", "tb"))
        await until(lambda: rig.state()["active"] == 2)
        blocked = asyncio.create_task(rig.run("a2", "ta"))  # tenant a is at its cap, and the host is full
        await until(lambda: rig.state()["queued"] == 1)
        behind = asyncio.create_task(rig.run("c1", "tc"))  # tenant c has room, but queued behind a's waiter
        await until(lambda: rig.state()["queued"] == 2)
        rig.let_go("b1")  # frees a host slot that tenant a's waiter may not take
        await until(lambda: "c1" in rig.started)
        assert "a2" not in rig.started and rig.state()["queued"] == 1
        rig.let_go("a1", "c1")
        await asyncio.gather(first, second, blocked, behind)
        assert sorted(rig.started[:2]) == ["a1", "b1"] and rig.started[2:] == ["c1", "a2"]
    drive(tmp_path, monkeypatch, body, max_active_runs=2, max_tenant_active_runs=1, max_queued_runs=16)


def test_one_tenant_cannot_fill_the_queue_and_another_tenant_can_still_wait(tmp_path, monkeypatch):
    from agentogami.adapters.sandbox_admission import SandboxAdmissionRefused
    async def body(rig):
        rig.hold("a1")
        tasks = [asyncio.create_task(rig.run("a1", "ta"))]
        await until(lambda: rig.started == ["a1"])
        for number, op in enumerate(("a2", "a3"), start=1):  # twice the tenant's active share (1) may wait
            tasks.append(asyncio.create_task(rig.run(op, "ta")))
            await until(lambda: rig.state()["queued"] == number)
        staged = sorted(path.name for path in rig.tmp_path.iterdir())
        with pytest.raises(SandboxAdmissionRefused) as refused:
            await asyncio.wait_for(rig.run("a4", "ta"), 2)
        assert refused.value.code == "tenant_queue_full" and isinstance(refused.value, ExecutionBusy)
        assert rig.begun == ["a1"] and sorted(path.name for path in rig.tmp_path.iterdir()) == staged
        # the global queue (16) has room: tenant b waits behind a's waiters instead of being refused
        tasks.append(asyncio.create_task(rig.run("b1", "tb")))
        await until(lambda: rig.state()["queued"] == 3)
        rig.let_go("a1")
        assert [result.exit_code for result in await asyncio.gather(*tasks)] == [0, 0, 0, 0]
    drive(tmp_path, monkeypatch, body, max_active_runs=1, max_tenant_active_runs=1, max_queued_runs=16)


def test_a_released_lease_cannot_release_a_slot_it_no_longer_holds():
    from agentogami.adapters.sandbox_admission import SandboxAdmission
    async def body():
        admission = SandboxAdmission(**ONE_PER_TENANT)
        deadline = time.monotonic() + 5
        first = await admission.acquire("ta", deadline=deadline)
        second = asyncio.create_task(admission.acquire("ta", deadline=deadline))
        await until(lambda: admission.snapshot()["queued"] == 1)
        first.release()
        granted = await second
        first.release()  # a second release of the first lease must not free the second one's slot
        assert admission.snapshot()["active"] == 1
        granted.release()
        assert admission.snapshot()["active"] == 0
    run_async(body())


def test_a_place_granted_in_the_turn_its_waiter_is_cancelled_is_passed_on():
    from agentogami.adapters.sandbox_admission import SandboxAdmission
    async def body():
        admission = SandboxAdmission(**ONE_PER_TENANT)
        deadline = time.monotonic() + 5
        first = await admission.acquire("ta", deadline=deadline)
        waiter = asyncio.create_task(admission.acquire("ta", deadline=deadline))
        await until(lambda: admission.snapshot()["queued"] == 1)
        first.release()  # grants the waiter's place now ...
        waiter.cancel()  # ... and the waiter is cancelled before it ever sees it
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert admission.snapshot() == {"active": 0, "queued": 0, "tenants": {}}
    run_async(body())


@pytest.mark.parametrize("field", ["max_active_runs", "max_tenant_active_runs", "max_queued_runs"])
@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "8", None])
def test_caps_must_be_positive_integers(field, bad):
    from agentogami.adapters.sandbox_admission import SandboxAdmission
    with pytest.raises(ValueError, match=field):
        SandboxAdmission(**{field: bad})


def host(tmp_path, **caps):
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    return TaskSandboxHost(image_digest=DIGEST, image=IMAGE, staging_root=tmp_path, limits=limits(20.0),
        scratch_quota_bytes=5 * 1024 * 1024, manifest_limit_bytes=65536, sandbox_python="python", **caps)


def test_the_host_defaults_are_conservative_and_one_controller_serves_every_backend(tmp_path):
    sandbox = host(tmp_path)
    first, second = sandbox.backend(None), sandbox.backend(None)
    # The host builds a new backend for every run: only a shared controller can enforce a cap across runs.
    assert first._admission is second._admission is sandbox.options["admission"]
    controller = first._admission
    assert (controller.max_active_runs, controller.max_tenant_active_runs, controller.max_queued_runs) == (8, 2, 16)
    assert controller.max_tenant_queued_runs == 4  # twice the tenant's active share, derived, not a fourth setting


def test_operator_config_sets_the_three_caps_and_a_bad_value_is_a_settings_error(tmp_path):
    from agentogami.hosts.settings import SettingsError
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    staging = tmp_path / "staging"
    staging.mkdir()
    values = dict(image_digest=DIGEST, image=IMAGE, staging_root=str(staging), limits=limits(20.0).model_dump(),
        scratch_quota_bytes=5 * 1024 * 1024, manifest_limit_bytes=65536, sandbox_python="python",
        max_active_runs=3, max_tenant_active_runs=1, max_queued_runs=4)
    path = tmp_path / "sandbox.json"
    path.write_text(json.dumps(values), encoding="utf-8")
    controller = configured_task_sandbox({"AGENTOGAMI_TASK_SANDBOX_CONFIG": str(path)}).options["admission"]
    assert (controller.max_active_runs, controller.max_tenant_active_runs, controller.max_queued_runs) == (3, 1, 4)
    path.write_text(json.dumps({**values, "max_queued_runs": 0}), encoding="utf-8")
    with pytest.raises(SettingsError):
        configured_task_sandbox({"AGENTOGAMI_TASK_SANDBOX_CONFIG": str(path)})
