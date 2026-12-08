"""04.51 / design 8.1,8.3; brain-growth4.2: the sole cap_exec.journal writer.

Intent commits once before launch. A duplicate is never launch permission.
Scope and generation are trusted host construction inputs, never sandbox input.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
import re

from sqlalchemy import Boolean, Column, DateTime, Integer, MetaData, Table, Text, insert, select, update
from sqlalchemy.dialects.postgresql import JSONB

from agentogami.contracts import ExecLimits, ExecRequest, ExecResult, Principal, RunFence, StaleGeneration
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope
from agentogami.adapters.egress_broker import Policy, authority


journal = Table("journal", MetaData(),
    *(Column(key, Text, nullable=False) for key in (
        "client_id", "tenant_id", "op_id", "run_id", "container_name", "network_mode",
        "fingerprint", "journal_ref", "state", "image_digest", "argv_hash")),
    Column("egress_used", Boolean, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("deadline", DateTime(timezone=True), nullable=False),
    Column("request", JSONB, nullable=False), Column("limits", JSONB, nullable=False),
    Column("result", JSONB(none_as_null=True)), Column("result_hash", Text),
    Column("egress_policy", JSONB(none_as_null=True)), Column("egress_policy_hash", Text),
    schema="cap_exec")


@dataclass(frozen=True)
class Observation:
    state: str
    request: ExecRequest | None = None
    limits: ExecLimits | None = None
    container_name: str | None = None
    network_mode: str | None = None
    deadline: datetime | None = None
    journal_ref: str | None = None
    fingerprint: str | None = None
    result: ExecResult | None = None
    egress_policy: dict | None = None
    egress_policy_hash: str | None = None


def _argv_hash(request):
    return hashlib.sha256(json.dumps(list(request.argv), separators=(",", ":")).encode()).hexdigest()


def _policy_evidence(request, network_mode, value):
    if network_mode == "none" and not request.egress_hosts and value is None:
        return None, None
    if network_mode != "broker" or not isinstance(value, dict) or set(value) != {"endpoints", "expires_at"}:
        raise PermissionError("execution egress evidence is inconsistent")
    try:
        policy = Policy(tuple(value["endpoints"]), value["expires_at"])
        if not policy.endpoints or set(map(authority, policy.endpoints)) != set(map(authority, request.egress_hosts)):
            raise ValueError("scope mismatch")
    except (TypeError, ValueError):
        raise PermissionError("execution egress evidence is inconsistent") from None
    data = {"endpoints": list(policy.endpoints), "expires_at": policy.expires_at}
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return data, digest


def _observation(row):
    request, limits = ExecRequest.model_validate(row["request"]), ExecLimits.model_validate(row["limits"])
    result = None if row["result"] is None else ExecResult.model_validate(row["result"])
    fingerprint = hashlib.sha256((request.model_dump_json() + "\n" + limits.model_dump_json()).encode()).hexdigest()
    policy, digest = _policy_evidence(request, row["network_mode"], row["egress_policy"])
    if (row["fingerprint"] != fingerprint or row["image_digest"] != request.image_digest
            or row["argv_hash"] != _argv_hash(request) or row["op_id"] != request.op_id
            or row["egress_used"] is not (row["network_mode"] == "broker") or row["egress_policy_hash"] != digest
            or (row["state"] == "begun") != (result is None)
            or (result is not None and (result.op_id != row["op_id"] or result.journal_ref != row["journal_ref"]
                or hashlib.sha256(result.model_dump_json().encode()).hexdigest() != row["result_hash"]))):
        raise PermissionError("execution journal evidence is inconsistent")
    return Observation(row["state"], request, limits, row["container_name"], row["network_mode"],
        row["deadline"], row["journal_ref"], row["fingerprint"], result, policy, digest)


class ExecutionJournal:
    def __init__(self, units, *, principal, run_id, generation, clock, recovery_fence=None):
        self.units = units
        self.principal = Principal.model_validate(principal.model_dump())
        self.scope = scope_of(self.principal)
        self.run_id, self.generation, self.clock = run_id, generation, clock
        self._recovery_fence = recovery_fence

    async def _locked_operation(self, uow, op_id):
        
        # reap_stale_run (774-815), with changes: run before operation, scoped;
        # no fabricated outcome and no replay when ownership is uncertain.
        run = (await uow.session.execute(select(tables.runs).where(
            tables.runs.c.run_id == self.run_id, *in_scope(tables.runs, self.scope),
        ).with_for_update())).mappings().first()
        if run is None or run["principal"] != self.principal.model_dump(mode="json"):
            raise PermissionError("execution scope differs from its run")
        op = (await uow.session.execute(select(tables.operations).where(
            tables.operations.c.op_id == op_id, tables.operations.c.run_id == self.run_id,
            *in_scope(tables.operations, self.scope),
        ).with_for_update())).mappings().first()
        if op is None or op["effect"] != "execute":
            raise PermissionError("execution requires its admitted operation")
        return run, op

    async def begin(self, principal, request, limits, container_name, *, network_mode, egress_policy=None):
        if self._recovery_fence is not None:
            raise PermissionError("recovery never grants launch permission")
        if principal != self.principal:
            raise PermissionError("execution principal changed")
        request = ExecRequest.model_validate(request.model_dump())
        limits = ExecLimits.model_validate(limits.model_dump())
        policy, policy_hash = _policy_evidence(request, network_mode, egress_policy)
        if policy is not None and self.clock().timestamp() >= policy["expires_at"]:
            raise PermissionError("execution egress approval expired")
        if not re.fullmatch(r"agentogami-exec-[0-9a-f]{32}", container_name):
            raise ValueError("invalid execution container identity")
        # Same exact serialization as DockerExecutionBackend.docker_argv.
        fingerprint = hashlib.sha256((request.model_dump_json() + "\n" + limits.model_dump_json()).encode()).hexdigest()
        ref = "execution:" + request.op_id
        
        # SQLiteSandboxAuditStore.begin/claim_pending (568-748), with changes:
        # Postgres run-row locking and I9 fencing replace BEGIN IMMEDIATE.
        async with self.units(self.scope) as uow:
            run, op = await self._locked_operation(uow, request.op_id)
            if (run["generation"] != self.generation or run["status"] != "running"
                    or op["generation"] != self.generation or op["status"] != "admitted"
                    or run["cancel_requested"] or run["lease_owner"] is None
                    or run["lease_expires_at"] is None or run["lease_expires_at"] <= self.clock()):
                raise StaleGeneration("execution is not currently admitted to this generation")
            prior = await self._row(uow, request.op_id)
            if prior is not None:
                raise PermissionError("execution already begun; never relaunch")
            deadline = min(run["deadline"], op["admitted_at"] + timedelta(seconds=limits.wall_time_s))
            # 04.59: carry the applicable existing approval expiry into the
            # worker's queued launch bound. This is a time ceiling, never a
            # replacement for the host's final current-authority validation.
            if op["approval_id"] is not None:
                approval_expiry = (await uow.session.execute(select(tables.approvals.c.expires_at).where(
                    *in_scope(tables.approvals, self.scope),
                    tables.approvals.c.approval_id == op["approval_id"],
                    tables.approvals.c.op_id == op["op_id"],
                ))).scalar_one_or_none()
                if approval_expiry is None:
                    raise PermissionError("execution call approval is unavailable")
                deadline = min(deadline, approval_expiry)
            else:
                task_scope = op["preconditions"].get("execution_scope")
                if task_scope is not None:
                    deadline = min(deadline, datetime.fromisoformat(task_scope["expires_at"].replace("Z", "+00:00")))
            if policy is not None:
                deadline = min(deadline, datetime.fromtimestamp(policy["expires_at"], tz=deadline.tzinfo))
            if self.clock() >= deadline:
                raise TimeoutError("execution original deadline expired")
            await uow.session.execute(insert(journal).values(
                client_id=self.scope.client_id, tenant_id=self.scope.tenant_id,
                op_id=request.op_id, run_id=self.run_id, generation=self.generation,
                container_name=container_name, network_mode=network_mode, fingerprint=fingerprint,
                journal_ref=ref, state="begun", deadline=deadline,
                image_digest=request.image_digest, argv_hash=_argv_hash(request),
                # Enabled egress is potentially used from admission onward; a
                # crash before telemetry cannot turn an unknown effect safe.
                egress_used=(network_mode == "broker"), egress_policy=policy, egress_policy_hash=policy_hash,
                request=request.model_dump(mode="json"), limits=limits.model_dump(mode="json")))
        # reference agent_runner.py:1161-1180: a failed/lost commit ACK never starts I/O.
        return ref

    async def _row(self, uow, op_id):
        return (await uow.session.execute(select(journal).where(
            journal.c.op_id == op_id, journal.c.run_id == self.run_id,
            *in_scope(journal, self.scope)))).mappings().first()

    async def launch_remaining(self, op_id):
        """Private backend bound: admission and queue time are never reset."""
        if self._recovery_fence is not None:
            raise PermissionError("recovery never grants launch permission")
        async with self.units(self.scope) as uow:
            run, op = await self._locked_operation(uow, op_id)
            if (run["generation"] != self.generation or op["generation"] != self.generation
                    or run["status"] != "running" or op["status"] != "admitted" or run["cancel_requested"]
                    or run["lease_expires_at"] is None or run["lease_expires_at"] <= self.clock()):
                raise StaleGeneration("execution launch is not owned by this generation")
            row = await self._row(uow, op_id)
            if row is None or _observation(row).state != "begun":
                raise PermissionError("execution has no unresolved launch intent")
            return max(0.0, (row["deadline"] - self.clock()).total_seconds())

    async def finish(self, principal, result):
        await self._finish(principal, result, "finished")

    async def reap(self, principal, result):
        if self._recovery_fence is None or not result.timed_out:
            raise PermissionError("reaping requires recovered deadline termination evidence")
        await self._finish(principal, result, "reaped")

    async def _finish(self, principal, result, state):
        if principal != self.principal:
            raise PermissionError("execution principal changed")
        result = ExecResult.model_validate(result.model_dump())
        async with self.units(self.scope) as uow:
            run, op = await self._locked_operation(uow, result.op_id)
            if self._recovery_fence is not None:
                await self._recovery_fence(uow, RunFence(run_id=self.run_id, generation=self.generation))
                if op["generation"] is None or op["generation"] >= self.generation:
                    raise StaleGeneration("execution has not been fenced by recovery")
            elif (run["generation"] != self.generation or run["status"] != "running"
                    or op["generation"] != self.generation or op["status"] != "admitted"):
                raise StaleGeneration("execution finish is not owned by this generation")
            row = await self._row(uow, result.op_id)
            if row is None or row["journal_ref"] != result.journal_ref:
                raise PermissionError("execution result has no matching intent")
            _observation(row)
            if row["generation"] != op["generation"]:
                raise PermissionError("execution journal generation evidence changed")
            if row["state"] != "begun":
                if row["result"] != result.model_dump(mode="json"):
                    raise PermissionError("execution terminal result already committed")
                return
            
            # SQLiteSandboxAuditStore._finish_pending: first terminal wins.
            await uow.session.execute(update(journal).where(
                journal.c.op_id == result.op_id, journal.c.run_id == self.run_id,
                journal.c.state == "begun", *in_scope(journal, self.scope),
            ).values(state=state, result=result.model_dump(mode="json"),
                result_hash=hashlib.sha256(result.model_dump_json().encode()).hexdigest()))

    async def observe(self, op_id):
        async with self.units(self.scope) as uow:
            _, op = await self._locked_operation(uow, op_id)
            row = await self._row(uow, op_id)
            if row is None:
                return Observation("absent")
            if row["generation"] != op["generation"]:
                raise PermissionError("execution journal generation evidence changed")
            return _observation(row)

    async def recovery_observe(self, op_id):
        if self._recovery_fence is None:
            raise PermissionError("execution observation requires a recovery fence")
        async with self.units(self.scope) as uow:
            await self._recovery_fence(uow, RunFence(run_id=self.run_id, generation=self.generation))
            _, op = await self._locked_operation(uow, op_id)
            if op["generation"] is None or op["generation"] >= self.generation:
                raise StaleGeneration("execution has not been fenced by recovery")
            # No begin of the old generation can pass the shared run-row lock
            # after this observation. Begun/absent-container is NOT this case.
            row = await self._row(uow, op_id)
            if row is None:
                return Observation("absent")
            if row["generation"] != op["generation"]:
                raise PermissionError("execution journal generation evidence changed")
            return _observation(row)

    async def result(self, op_id):
        return (await self.observe(op_id)).result
