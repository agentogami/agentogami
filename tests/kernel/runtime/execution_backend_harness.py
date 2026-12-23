"""Real Rig composition and deterministic fake backend for 03.22; no host process."""
import httpx
from sqlalchemy import select

from agentogami.contracts import AgentSpec, ExecLimits, ExecRequest, ExecResult, ExecutionBusy
from agentogami.kernel.compose import Composer
from agentogami.hosts.requirements import act_requirements
from agentogami.kernel.compose.tools import collect_bindings
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.policy.decisions import ApprovalDecisions
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.testing.census import Minted, Redeemed, ToolCensus
from execute_harness import Call, Rig, Turn, deploy_file, spec
from test_dispatch_admission import Authority
import i14_probe_tools  # noqa: F401


class FakeBackend:
    def __init__(self, rig, *, failure=None):
        self.rig, self.failure = rig, failure
        self.calls, self.before, self.lookups = [], [], []

    async def run(self, request, limits):
        action = authorized_action()
        async with self.rig.probe.engine.connect() as connection:
            operation = (await connection.execute(select(tables.operations).where(
                tables.operations.c.op_id == request.op_id))).mappings().one()
            approval = (await connection.execute(select(tables.approvals).where(
                tables.approvals.c.approval_id == action.approval_id))).mappings().one()
            reservation = (await connection.execute(select(tables.reservations).where(
                tables.reservations.c.attempt_id == action.reservation_id))).mappings().one()
        self.before.append((dict(operation), dict(approval), dict(reservation), action))
        self.calls.append((request, limits))
        if self.failure == "lost":
            raise RuntimeError("backend response lost after execution")
        if self.failure == "busy":
            raise ExecutionBusy("sandbox admission queue is full")
        if self.failure == "not-started":
            from agentogami.adapters.execution import ExecutionNotStarted
            raise ExecutionNotStarted("execution image or egress is not approved")
        if self.failure == "over-ceiling":
            return await _real_backend_over_its_ceiling(request, limits)
        op_id = "wrong-operation" if self.failure == "wrong-op" else request.op_id
        return ExecResult(op_id=op_id, exit_code=7, stdout_excerpt="report\u200b completed",
                          stderr_excerpt="", truncated=False, timed_out=False,
                          scratch_files=(), journal_ref="fake-durable-journal")

    async def result(self, op_id):
        self.lookups.append(op_id)
        return None


async def _real_backend_over_its_ceiling(request, limits):
    """The real Docker backend's own pre-start checks on files past its manifest ceiling (live run par-s2-p14-0202: the
    workbench outgrew 65,536 bytes). Nothing reaches Docker: the check refuses before staging."""
    import tempfile
    from agentogami.adapters.execution import DockerExecutionBackend
    from agentogami.contracts import BlobRef, ExecFile, Principal

    async def authorize(req):
        return Principal(client_id="c", tenant_id="t", subject_id="s", kind="user", scopes=frozenset())

    async def never(*args, **kwargs):
        raise AssertionError("refused before any read or journal call")
    journal = type("Journal", (), {"begin": never, "finish": never, "result": never})()
    files = tuple(ExecFile(path=f"work/tries/{n}.json", ref=BlobRef(name="b" * 32, sha256="0" * 64, size=30_000))
                  for n in (1, 2, 3))
    with tempfile.TemporaryDirectory() as root:
        backend = DockerExecutionBackend(approved_images={request.image_digest: "python@" + request.image_digest},
            authorize=authorize, read_blob=never, journal=journal, staging_root=root, manifest_limit_bytes=65_536)
        return await backend.run(request.model_copy(update={"files": files}), limits)


class ExecutionCase:
    def __init__(self, db, mode, environment="dev", *, failure=None, client_staff=True, turns=None, tools=(), **rig):
        raw = spec(tools=("i14_probe_tools", *tools), profile="act").model_dump(mode="json")
        raw["audience"] = "internal"
        raw["policy"]["approvals"] = {"run_script": {"reviewers": {"role": "supervisor"}}}
        self.rig = Rig(db, turns or [Turn(calls=(Call("run_script", {"name": "report"}),)), Turn(text="done")],
            allowed_tools=frozenset({"run_script"}), scopes=frozenset({"tools.execute"}),
            agent=AgentSpec.model_validate(raw), observer=ToolCensus(),
            deploy=deploy_file().model_copy(update={"environment": environment}), **rig)
        self.authority = Authority(self.rig)
        from dataclasses import replace
        original = self.authority.current
        async def current(*args):
            found = await original(*args)
            return None if found is None else replace(found, client_staff=client_staff)
        self.authority.current = current
        self.backend = FakeBackend(self.rig, failure=failure)
        limits = ExecLimits(cpus=1.0, memory_bytes=64, max_processes=1, wall_time_s=10.0, output_bytes=1024)
        self.binding = None if mode is None else _ExecutionBinding(self.backend, mode, limits, {
            "run_script": lambda action: ExecRequest(op_id="untrusted-placeholder", image_digest="sha256:" + "0" * 64,
                argv=("report", action.prepared.args["name"]), files=(), scratch_quota_bytes=0, egress_hosts=()),
        }, environment)

    def check(self):
        return Composer(client_id=self.rig.client_id, deploy=self.rig.deploy, units=None, budget=None,
                        secrets=None, ceiling=None, execution=self.binding,
                        act_requirements=act_requirements()).validate(self.rig.agent)

    def start(self, *, assembler=None):
        first = self.rig.execute(execution=self.binding, authority=self.authority, assembler=assembler)
        assert first.error is None
        return first.lease.run_id

    def approve(self, run_id):
        [approval] = self.rig.db.rows("approvals", "run_id=:r AND status='pending'", {"r": run_id})

        async def go(engine):
            async def decided(run, scope):
                pass
            service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), self.authority,
                tools=tuple(b.spec for b in collect_bindings(self.rig.agent.tools.modules)),
                clock=self.rig.clock, approvals_decided=decided)
            actor = self.rig.principal().model_copy(update={"subject_id": "reviewer"})
            return await service.decide(approval["approval_id"], actor, "approve", approval["revision"])
        return self.rig.db.run(go)

    def resume(self, run_id):
        async def go(engine):
            async with httpx.AsyncClient(transport=self.rig.census) as client:
                runtime = await self.rig.wired(engine, client, execution=self.binding, authority=self.authority)
                await runtime.resume(run_id, self.rig.principal())
                [lease] = await runtime.claim("execution-worker", 1)
                await runtime.execute(lease)
        self.rig.db.run(go)

    def operations(self, run_id):
        return self.rig.db.rows("operations", "run_id=:r", {"r": run_id})

    def approvals(self, run_id):
        return self.rig.db.rows("approvals", "run_id=:r", {"r": run_id})

    def state_rows(self, table):
        return self.rig.db.rows(table, "client_id=:c", {"c": self.rig.client_id})

    def executions(self):
        return list(self.backend.calls)

    def native_calls(self):
        return list(self.rig.probe.looked)

    def admission_observations(self):
        return list(self.backend.before)

    def result(self, run_id):
        return self.rig.result(run_id)

    def token_counts(self):
        return len(self.rig.observer.of(Minted)), len(self.rig.observer.of(Redeemed))

    def events(self, run_id):
        return self.rig.events(run_id)
