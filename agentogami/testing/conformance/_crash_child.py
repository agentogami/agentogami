"""B4's six actual boundary delays; only a live subprocess is killed.

Hermes@0a374d167 persistence/_harness.py supplies the existing kill/park/reap.
04.38@00d71bb test_capability_spill_boundary.py supplies reconstruction and
bounded early-error diagnostics. These hooks delay, never manufacture outcomes.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import json
import os
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.engine import make_url
from pydantic_ai.messages import ToolReturnPart

from agentogami.hosts.task_artifacts import OwnedArtifactWrites
from agentogami.kernel.dispatch import KernelToolCapability
from agentogami.kernel.dispatch.admission import Admission, AdmittedAction
from agentogami.kernel.dispatch.audit_unit import FencedAudit
from agentogami.kernel.runtime import Runtime
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.testing.db import PgSchema
from agentogami.testing.reference import harness
from agentogami.testing.conformance._crash_fixture import CrashKernel, entries, rows

ADMITTING = ContextVar("b4-in-admission", default=False)


@contextmanager
def observe_provider(kernel):
    original = harness.ReferenceRouter.handle_async_request
    async def send(router, request):
        body = json.loads(await request.aread())
        destination = kernel.destination
        results = [part for message in body.get("messages", []) for part in message.get("content", [])
                   if isinstance(part, dict) and part.get("type") == "tool_result"]
        if results:
            events = await rows(router._engine, tables.outbox_events, destination.run_id)
            if destination.effect == "READ":
                assert any(e["type"] == "tool.audited" for e in events), "provider before READ audit COMMIT"
            else:
                [operation] = await rows(router._engine, tables.operations, destination.run_id)
                assert operation["status"] in {"succeeded", "failed", "resolved"}
        destination.record("provider", {"results": results})
        return await original(router, request)
    with patch.object(harness.ReferenceRouter, "handle_async_request", send):
        yield


@contextmanager
def delays(kernel):
    destination = kernel.destination
    original_transaction, original_exit = Admission._transaction, SqlUnitOfWork.__aexit__
    original_audit = FencedAudit.write
    original_present, original_checkpoint = KernelToolCapability._present, Runtime._checkpoint

    async def transaction(self, *args, **kwargs):
        token = ADMITTING.set(True)
        try:
            result = await original_transaction(self, *args, **kwargs)
        finally:
            ADMITTING.reset(token)
        if isinstance(result, AdmittedAction):
            destination.stop("F2")
        return result

    async def audit(self, *args, **kwargs):
        token = ADMITTING.set(True)
        try:
            await original_audit(self, *args, **kwargs)
        finally:
            ADMITTING.reset(token)
        destination.stop("F2")

    async def exit_unit(self, typ, error, tb):
        if ADMITTING.get() and error is None and destination.point == "F1":
            async def before():
                if destination.effect != "READ":
                    local = (await self.session.execute(select(tables.operations).where(
                        tables.operations.c.run_id == destination.run_id))).mappings().one()
                    assert local["status"] == "admitted", "F1 must be after intent but before COMMIT"
                    local_approval = (await self.session.execute(select(tables.approvals.c.status).where(
                        tables.approvals.c.run_id == destination.run_id))).scalar_one()
                    local_hold = (await self.session.execute(select(tables.reservations.c.status).where(
                        tables.reservations.c.run_id == destination.run_id,
                        tables.reservations.c.purpose == "tool"))).scalar_one()
                    assert local_approval == "consumed" and local_hold == "held"
                    [visible] = await rows(destination.engine, tables.operations, destination.run_id)
                    assert visible["status"] == "awaiting_approval", "F1 intent already committed"
                else:
                    visible = await rows(destination.engine, tables.outbox_events, destination.run_id)
                    assert not any(e["type"] == "tool.audited" for e in visible)
                destination.stop("F1")
            self.before_commit(before)
        return await original_exit(self, typ, error, tb)

    async def present(self, deps, call_id, value, limit):
        if destination.effect != "READ":
            [operation] = await rows(destination.engine, tables.operations, destination.run_id)
            assert operation["status"] == "succeeded", "F5/F6 must be after outcome COMMIT"
            destination.stop("F5")
        shown = await original_present(self, deps, call_id, value, limit)
        if destination.point == "F6":
            assert entries(destination.root / "spill-failure"), "F6 real spill failure not reached"
            assert "Full output could not be saved" in shown
            destination.stop("F6")
        return shown

    async def put(self, *args, **kwargs):
        # S3: a native spill's bytes go through the owned write port, after its intent commits.
        destination.record("spill-failure", {"failed": True})
        raise OSError("B4 injected artifact storage failure")

    async def checkpoint(self, step, agent_run, request, *args, **kwargs):
        result = await original_checkpoint(self, step, agent_run, request, *args, **kwargs)
        if destination.effect == "READ" and any(isinstance(p, ToolReturnPart) for p in request.parts):
            destination.stop("F5")
        return result

    with patch.object(Admission, "_transaction", transaction), patch.object(FencedAudit, "write", audit), \
         patch.object(SqlUnitOfWork, "__aexit__", exit_unit), patch.object(KernelToolCapability, "_present", present), \
         patch.object(Runtime, "_checkpoint", checkpoint):
        if destination.point == "F6":
            with patch.object(OwnedArtifactWrites, "write", put):
                yield
        else:
            yield


def main():
    import agentogami
    import pytest
    import importlib.util
    assert Path(agentogami.__file__).resolve().parents[1] == Path.cwd()
    root = Path(os.environ["B4_ROOT"])
    config = json.loads((root / "child.json").read_text())
    schema = PgSchema(config["schema"], make_url(config["url"]))
    harness._STORES[schema.name] = schema  # use existing migrated schema; child never owns/drop it
    kernel = CrashKernel(schema, root, config["effect"], config["point"], killing=True)
    kernel.client_id = config["client_id"]
    kernel.principal = kernel.principal.model_copy(update={"client_id": kernel.client_id})
    kernel.clock.now = datetime.fromisoformat(config["clock"])
    kernel._scripts = {config["run_id"]: tuple((name, args) for name, args in config["script"])}
    kernel.destination.run_id = config["run_id"]
    # Reuse the suite's network guard in a standalone child (04.38 pattern).
    with pytest.MonkeyPatch.context() as monkeypatch:
        definition = importlib.util.spec_from_file_location("b4_network_guard", Path.cwd() / "tests/conftest.py")
        guard = importlib.util.module_from_spec(definition)
        definition.loader.exec_module(guard)
        guard._block_external_network.__wrapped__(monkeypatch)
        async def execute(host):
            [lease] = await host.runtime.claim("b4-killed-worker", 1)
            assert lease.run_id == config["run_id"]
            await host.runtime.execute(lease)
        with observe_provider(kernel), delays(kernel):
            kernel._drive(execute)
