"""Native queued and resumed READ runs retain pre-3.1 customer spec pins."""
import hashlib
import json

import httpx
import pytest
from sqlalchemy import insert, select, text, update

from execute_harness import LOOK, Call, Rig, Turn, spec
from runtime_harness import recover_by_hand
from agentogami.contracts import CONTRACTS_VERSION
from agentogami.kernel.compose.run_specs import resolve_run_spec
from agentogami.kernel.state import tables


@pytest.mark.postgres
@pytest.mark.parametrize("state", ["queued", "resumed"])
def test_native_read_run_uses_immutable_legacy_customer_pin(runtime_db, state):
    raw = spec().model_dump(mode="json")
    raw.pop("audience", None)
    digest = hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "legacy-read"}),)), Turn(text="Legacy read completed.")])
    async def stored(connection):
        return (await connection.execute(text(
            "SELECT xmin::text, spec, report, core_release, created_at FROM spec_snapshots "
            "WHERE client_id=:c AND spec_hash=:h"), {"c": rig.client_id, "h": digest})).one()
    async def scenario(engine):
        async with engine.begin() as connection:
            await connection.execute(insert(tables.spec_snapshots).values(
                client_id=rig.client_id, tenant_id="*", spec_hash=digest, spec=raw, report={}, core_release="3.0.0"))
        async with engine.connect() as connection:
            before = await stored(connection)
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            runtime._run_spec_resolver = resolve_run_spec
            run_id = await runtime.start(rig.principal(), rig.session_id, "Read the legacy record.", "legacy-run")
            # Legacy spec/package provenance does not change this admission's
            # real contract origin. Different contract majors remain unexecutable.
            async with engine.begin() as connection:
                await connection.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(
                    spec_hash=digest))
                admission = (await connection.execute(select(tables.outbox_events.c.payload).where(
                    tables.outbox_events.c.run_id == run_id,
                    tables.outbox_events.c.type == "run.admitted"))).scalar_one()
                # Keep the simulated legacy run and its admission binding coherent.
                await connection.execute(update(tables.outbox_events).where(
                    tables.outbox_events.c.run_id == run_id,
                    tables.outbox_events.c.type == "run.admitted").values(payload={**admission, "spec_hash": digest}))
            if state == "resumed":
                [abandoned] = await runtime.claim("old-worker", 1)
                await recover_by_hand(engine, run_id, abandoned.generation)
                async with engine.begin() as connection:
                    await connection.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(
                        resume_requested=False))
                await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("current-worker", 1)
            assert lease.run_id == run_id
            await runtime.execute(lease)
            assert (await runtime.result(run_id, rig.principal())).status.value == "completed"
        async with engine.connect() as connection:
            assert await stored(connection) == before, "register/execute rewrote the legacy spec snapshot"
            assert (await connection.execute(select(tables.runs.c.spec_hash, tables.runs.c.contracts_version).where(
                tables.runs.c.run_id == run_id))).one() == (digest, CONTRACTS_VERSION)
    runtime_db.run(scenario)
    assert len(rig.census.requests) == 2 and rig.probe.looked
