"""04.39/03.17 union: target ownership precedes source locks and publication."""

import asyncio
from uuid import uuid4

import pytest
from runtime_harness import Ports, make_runtime, principal, wait_until_one_waits_on_a_lock
from sqlalchemy import insert, select
from test_attachments import MemoryStore, service

from agentogami.contracts import NotFound
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.request_keys import request_key_digest

pytestmark = pytest.mark.postgres


def test_fresh_target_foreign_attachment_refuses_before_source_row_lock(runtime_db, monkeypatch):
    from agentogami.kernel.runtime import fresh
    target_id = uuid4()
    target = f"session_{target_id.hex}"
    source = runtime_db.seed_run(uuid4().hex, "interrupted")
    monkeypatch.setattr(fresh, "uuid4", lambda: target_id)

    async def go(engine):
        units = SqlUnitOfWorkFactory(engine)
        await service(units, MemoryStore()).ingest(principal("upload-owner"), target, b"owned", "fact.txt")
        runtime = make_runtime(engine, Ports())
        # A separate transaction holds the source. A target-owner refusal must
        # happen first, never block on this row or leak its existence.
        async with engine.begin() as holder:
            await holder.execute(select(tables.runs.c.run_id).where(tables.runs.c.run_id == source).with_for_update())
            with pytest.raises(NotFound):
                await asyncio.wait_for(runtime._continue_fresh(source, principal(), "continue", "foreign-target"), 5)
        async with engine.connect() as conn:
            assert not (await conn.execute(select(tables.run_requests).where(
                tables.run_requests.c.request_key == request_key_digest("foreign-target")))).first()
            assert not (await conn.execute(select(tables.runs).where(tables.runs.c.session_id == target))).first()
    runtime_db.run(go)


def test_fresh_target_admission_and_upload_share_owner_lock(runtime_db, monkeypatch):
    from agentogami.kernel.runtime import fresh
    target_id = uuid4()
    target = f"session_{target_id.hex}"
    source_session = uuid4().hex
    source = runtime_db.seed_run(source_session, "interrupted")
    monkeypatch.setattr(fresh, "uuid4", lambda: target_id)
    tag = f"fresh-attachment-{uuid4().hex}"

    async def go(engine):
        async with engine.begin() as conn:
            await conn.execute(insert(tables.messages).values(client_id="c1", tenant_id="t1",
                run_id=source, idx=0, session_id=source_session, segment_id="old-segment",
                payload={"kind": "request", "parts": [{"part_kind": "future-sdk-part", "content": "old"}]},
                sdk_version="future"))
        reached, release = asyncio.Event(), asyncio.Event()
        async def gate():
            reached.set()
            await asyncio.wait_for(release.wait(), 5)
        ports = Ports()
        ports.root_scope.gate = gate
        runtime = make_runtime(engine, ports)
        admission = asyncio.create_task(runtime._continue_fresh(source, principal(), "continue", "first-target"))
        await asyncio.wait_for(reached.wait(), 5)
        upload = asyncio.create_task(service(SqlUnitOfWorkFactory(engine), MemoryStore()).ingest(
            principal("upload-owner"), target, b"loser", "fact.txt"))
        waiting = asyncio.create_task(wait_until_one_waits_on_a_lock(engine, tag))
        try:
            done, _ = await asyncio.wait({upload, waiting}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        finally:
            release.set()
            if not waiting.done():
                waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            fresh_id, outcome = await asyncio.gather(admission, upload, return_exceptions=True)
        assert waiting in done and upload not in done, "upload must wait for fresh target ownership"
        assert waiting.exception() is None
        assert isinstance(fresh_id, str) and isinstance(outcome, NotFound)
        assert await runtime._continue_fresh(source, principal(), "continue", "first-target") == fresh_id
        async with engine.connect() as conn:
            assert (await conn.execute(select(tables.runs.c.run_id).where(
                tables.runs.c.session_id == target))).scalars().all() == [fresh_id]
            assert not (await conn.execute(select(tables.attachment_sources).where(
                tables.attachment_sources.c.session_id == target))).first()
    runtime_db.run(go, application_name=tag)
