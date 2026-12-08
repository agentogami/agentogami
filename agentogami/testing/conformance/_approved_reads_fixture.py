"""03.21's private READ destination and host adapter; no alternate kernel.

Reuses the reviewed reference host, authenticated approval route, census transport
and Hermes-derived fsynced journal. Only the read body and provider are fixtures.
"""
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import replace
import json
import os

import httpx
from pydantic import BaseModel
from sqlalchemy import select

from agentogami.api import ALWAYS, EffectClass, ToolOutcome, ToolSpec, tool
from agentogami.contracts import AgentSpec
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.scanner import Scanner
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.faults import park
from agentogami.testing.faults.harness import kill_at_barrier, spawn_child
from agentogami.testing.reference.act import ACT_SECRETS, ActReferenceKernel, act_client
from agentogami.testing.reference.desk import _journal
from agentogami.testing.reference.harness import (
    LEASE_S, ReferenceKernel, ReferenceRouter, ScanPasses,
)

READ = "b9.read_payroll"
RESULT = "b9-payroll-result " + "payroll row\n" * 20_000
_DESTINATION = ContextVar("b9-approved-read-destination", default=None)


class PayrollQuery(BaseModel):
    payroll_id: str


@tool(ToolSpec(name=READ, version="1", input_model=PayrollQuery, effect=EffectClass.READ,
               scopes={"orders.read"}, approval=ALWAYS, max_result_tokens=1000))
async def read_payroll(action, context):
    """Read a payroll after the owner has approved this exact call."""
    engine, path, barrier = _DESTINATION.get()
    # Independent connection: no in-memory callback can stand in for COMMIT.
    async with engine.connect() as connection:
        operation = (await connection.execute(select(tables.operations).where(
            tables.operations.c.op_id == action.prepared.op_id))).mappings().one_or_none()
        assert operation is not None, "approved READ body ran without an admitted operation"
        approval = (await connection.execute(select(tables.approvals).where(
            tables.approvals.c.approval_id == action.approval_id))).mappings().one()
        events = (await connection.execute(select(tables.outbox_events).where(
            tables.outbox_events.c.op_id == action.prepared.op_id))).mappings().all()
    assert operation["status"] == "admitted" and approval["status"] == "consumed"
    assert operation["approval_id"] == approval["approval_id"] == action.approval_id
    assert operation["tool_call_id"] == action.prepared.call_key[1]
    assert sum(event["type"] == "operation.admitted" for event in events) == 1
    attempts = [event for event in events if event["type"] == "operation.attempt"]
    assert len(attempts) == 1
    identity = {"op_id": operation["op_id"], "approval_id": action.approval_id,
                "tool_call_id": operation["tool_call_id"], "attempt_id": attempts[0]["attempt_id"],
                "pid": os.getpid()}
    _journal(path, {"kind": "entered", **identity})
    if barrier is not None:
        park(barrier)  # live hard kill, after consumed approval and admitted attempt
    _journal(path, {"kind": "completed", **identity})
    return ToolOutcome.success(receipt={"source": "payroll-1"}, model_result=RESULT)


def fixture_client(client):
    client = act_client(client)
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = [__name__]
    raw["policy"]["approvals"] = {READ: {"reviewers": {"role": "supervisor", "not_requester": True}}}
    return replace(client, spec=AgentSpec.model_validate(raw))


@contextmanager
def destination(engine, path, barrier=None):
    token = _DESTINATION.set((engine, path, barrier))
    try:
        yield
    finally:
        _DESTINATION.reset(token)


def journal(path):
    return [] if not path.exists() else [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class ObservedRouter(ReferenceRouter):
    """Observe committed outcomes/audits at the actual provider-send boundary."""

    def __init__(self, engine, scripts, transports, path):
        super().__init__(engine, scripts, transports)
        self.path = path

    async def handle_async_request(self, request):
        body = json.loads(await request.aread())
        returns = [block for message in body["messages"] for block in message["content"]
                   if isinstance(block, dict) and block.get("type") == "tool_result"]
        observed = []
        async with self._engine.connect() as connection:
            for result in returns:
                call_id = result["tool_use_id"]
                # The run is resolved by the gateway's real admitted model attempt.
                from agentogami.kernel.gateway import ATTEMPT_HEADER
                run_id, _ = await self._run_of(request.headers[ATTEMPT_HEADER])
                operation = (await connection.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run_id,
                    tables.operations.c.tool_call_id == call_id))).mappings().one_or_none()
                assert operation is not None, "provider received READ result without its operation"
                events = (await connection.execute(select(tables.outbox_events).where(
                    tables.outbox_events.c.op_id == operation["op_id"]))).mappings().all()
                outcomes = [event for event in events if event["type"] == "operation.outcome"]
                audits = [event for event in events if event["type"] == "tool.audited"]
                observed.append({"op_id": operation["op_id"], "tool_call_id": call_id,
                    "status": operation["status"], "receipt": operation["receipt"],
                    "outcome_id": outcomes[0]["event_id"] if len(outcomes) == 1 else None,
                    "audit_id": audits[0]["event_id"] if len(audits) == 1 else None,
                    "outcome_count": len(outcomes), "audit_count": len(audits),
                    "audited_call": audits[0]["payload"]["tool_call_id"] if len(audits) == 1 else None,
                    "content": result["content"]})
        # Record every incoming send BEFORE asserting. A gateway retry must not
        # hide an earlier send that saw missing durability.
        _journal(self.path, {"kind": "provider", "returns": observed})
        for row in observed:
            assert row["status"] in {"succeeded", "failed"}
            assert row["outcome_count"] == row["audit_count"] == 1, "provider continued before durable outcome/audit"
            assert row["audited_call"] == row["tool_call_id"]
        return await super().handle_async_request(request)


class ApprovedReadCase(ActReferenceKernel):
    """Fresh production host per step, with the existing real approval route."""

    def __init__(self, schema):
        super().__init__(schema)
        self.body_log = self._dir / "b9-body.jsonl"
        self.provider_log = self._dir / "b9-provider.jsonl"

    def _reference_client(self):
        return fixture_client(ReferenceKernel._reference_client(self))

    @asynccontextmanager
    async def _kernel(self, store):
        # Exactly bootstrap -> open_kernel, including 03.17's actual recovery.
        async with bootstrap(self._settings(store), secrets=self._secrets()) as host:
            router = ObservedRouter(host.engine, self._scripts, self._transports, self.provider_log)
            async with httpx.AsyncClient(transport=router) as http:
                with destination(host.engine, self.body_log):
                    async with open_kernel(host, self._reference_client(), http_client=http, clock=self.clock) as kernel:
                        yield kernel

    def start_read(self):
        run = ReferenceKernel.start(self, "read payroll p-1 twice", script=[
            (READ, {"payroll_id": "p-1"}), (READ, {"payroll_id": "p-1"}),
        ])
        return run.run_id, self.execute()

    def body_calls(self):
        return journal(self.body_log)

    def provider_requests(self):
        return journal(self.provider_log)

    def execute(self):
        async def execute(kernel):
            [lease] = await kernel.runtime.claim("b9-worker", 1)
            await kernel.runtime.execute(lease)
            return await kernel.runtime.result(lease.run_id, self.principal)
        return self._drive(execute)

    def kill_inside_read(self):
        barrier = self._dir / "b9-read-running"
        env = self._worker_environ(barrier)
        env.update(ACT_SECRETS)
        env.update(AGENTOGAMI_B9_BODY=str(self.body_log), AGENTOGAMI_B9_PROVIDER=str(self.provider_log))
        child = spawn_child("from agentogami.testing.conformance._approved_reads_child import main\nmain()\n", env=env)
        kill_at_barrier(child, barrier, what="B9 admitted approved READ body")
        return child.returncode

    def scan(self):
        async def scan(kernel):
            scanner = Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted)
            live = await scanner.scan_once()
            self.clock.advance(LEASE_S + 1)
            return ScanPasses(live, await scanner.scan_once())
        return self._drive(scan)

    def resume_read(self, run_id):
        self.request_resume(run_id)
        return self.execute()

    def snapshot(self, run_id):
        async def snapshot(engine):
            async with engine.connect() as connection:
                rows = {}
                for name in ("operations", "approvals", "outbox_events", "messages", "runs"):
                    table = getattr(tables, name)
                    statement = select(table).where(table.c.run_id == run_id, table.c.client_id == self.client_id)
                    if name == "messages":
                        statement = statement.order_by(table.c.idx)
                    if name == "outbox_events":
                        statement = statement.order_by(table.c.seq)
                    rows[name] = [dict(row) for row in (await connection.execute(statement)).mappings()]
                return rows
        return self._on_store(snapshot)
