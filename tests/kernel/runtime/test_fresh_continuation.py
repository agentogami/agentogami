"""03.17: source receipts stay immutable; fresh notes obey current authority."""
import asyncio
import json

import httpx
import pytest
from sqlalchemy import insert, select, update

from agentogami.contracts import ToolOutcome
from agentogami.kernel.dispatch.receipt import bounded_receipt
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest
from test_operation_reconciliation import admitted_write

pytestmark = pytest.mark.postgres
UNREADABLE = {"kind": "request", "parts": [{"part_kind": "future-part", "content": "unreadable-old-history"}]}


@pytest.mark.parametrize("access", ["allowed", "omitted", "revoked", "missing"])
def test_fresh_note_lists_only_currently_authorized_final_operations(runtime_db, monkeypatch, access):
    rig, source, held = admitted_write(runtime_db, monkeypatch)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            runtime._continuation_note = runtime._assembler.continuation_note
            rig.clock.advance(31)
            await runtime.recover(source)
            service = held["service"]
            service.units, service.budget = runtime._units, rig.budget
            marker = "private-receipt-bytes" * (5000 if access == "omitted" else 1)
            result = ToolOutcome.success(receipt={"private": marker}, model_result=marker)
            await service.outcome(held["deps"], held["admitted"], result, bounded_receipt(result))
            async with engine.begin() as conn:
                await conn.execute(insert(tables.messages).values(client_id=rig.client_id, tenant_id="t1",
                    run_id=source, idx=99, session_id=rig.session_id, segment_id=held["deps"].identity.segment_id,
                    payload=UNREADABLE, sdk_version="future"))
            first, duplicate = await asyncio.gather(*[
                runtime._continue_fresh(source, rig.principal(), "Please continue", "fresh-key") for _ in range(2)])
            assert first == duplicate
            # Authority is checked at execution after request admission, not snapshotted in the note.
            authority = runtime._assembler._authority
            if access == "revoked":
                authority.scopes = frozenset()
            elif access == "missing":
                authority.missing = True
            restarted = await rig.wired(engine, client)
            restarted._continuation_note = restarted._assembler.continuation_note
            [lease] = await restarted.claim("fresh-worker", 1)
            assert lease.run_id == first
            await restarted.execute(lease)
            return first
    fresh = runtime_db.run(go)
    messages = runtime_db.rows("messages", "run_id=:r", {"r": fresh})
    notes = [p["content"] for row in messages for p in row["payload"]["parts"] if p["part_kind"] == "system-prompt"]
    note = next(n for n in notes if "Fresh continuation" in n)
    if access in {"allowed", "omitted"}:
        assert "probe.write" in note and "succeeded" in note, "note must list authorized committed final operations"
    else:
        assert "probe.write" not in note and "withheld" in note
    payloads = json.dumps([row["payload"] for row in messages])
    assert "private-receipt-bytes" not in payloads
    assert "unreadable-old-history" not in payloads
    assert not any(p["part_kind"] == "tool-return" for row in messages for p in row["payload"]["parts"])
    assert len(rig.census.requests) == 2 and not rig.probe.looked
    assert runtime_db.rows("messages", "run_id=:r AND idx=99", {"r": source})[0]["payload"] == UNREADABLE


@pytest.mark.parametrize("refusal", ["unresolved", "contract_major", "redacted_source"])
def test_fresh_continuation_refusal_rolls_back_request_and_run(runtime_db, monkeypatch, refusal):
    from agentogami.contracts import Conflict, GuardViolation, IncompatibleContract
    from agentogami.kernel.events import outbox
    rig, source, held = admitted_write(runtime_db, monkeypatch)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(31)
            await runtime.recover(source)
            if refusal != "unresolved":
                service = held["service"]
                service.units, service.budget = runtime._units, rig.budget
                outcome = ToolOutcome.success(model_result="stored")
                await service.outcome(held["deps"], held["admitted"], outcome, bounded_receipt(outcome))
            async with engine.begin() as conn:
                await conn.execute(insert(tables.messages).values(client_id=rig.client_id, tenant_id="t1",
                    run_id=source, idx=99, session_id=rig.session_id, segment_id=held["deps"].identity.segment_id,
                    payload=UNREADABLE, sdk_version="future"))
                if refusal == "contract_major":
                    await conn.execute(update(tables.runs).where(tables.runs.c.run_id == source).values(contracts_version="999.0.0"))
            original = outbox.redact_payload
            def redact(payload):
                result = original(payload)
                if "fresh_from" in result:
                    result["fresh_from"] = "[REDACTED]"
                return result
            with monkeypatch.context() as fault:
                if refusal == "redacted_source":
                    fault.setattr(outbox, "redact_payload", redact)
                expected = {"unresolved": Conflict, "contract_major": IncompatibleContract,
                            "redacted_source": GuardViolation}[refusal]
                with pytest.raises(expected):
                    await runtime._continue_fresh(source, rig.principal(), "Continue", "must-rollback")
            async with engine.connect() as conn:
                assert (await conn.execute(select(tables.run_requests.c.run_id).where(
                    tables.run_requests.c.client_id == rig.client_id,
                    tables.run_requests.c.request_key == request_key_digest("must-rollback")))).first() is None
                assert len((await conn.execute(select(tables.runs.c.run_id).where(
                    tables.runs.c.client_id == rig.client_id))).all()) == 1
    runtime_db.run(go)
    assert len(rig.census.requests) == 1 and not rig.probe.looked
    assert runtime_db.rows("messages", "run_id=:r AND idx=99", {"r": source})[0]["payload"] == UNREADABLE


@pytest.mark.parametrize("gap", ["before_checkpoint", "after_checkpoint"])
def test_fresh_note_survives_checkpoint_crash_without_duplicate_or_missing_note(runtime_db, monkeypatch, gap):
    from agentogami.contracts import StateUnavailable
    from agentogami.kernel.runtime import Runtime
    rig, source, held = admitted_write(runtime_db, monkeypatch)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            runtime._continuation_note = runtime._assembler.continuation_note
            rig.clock.advance(31)
            await runtime.recover(source)
            service = held["service"]
            service.units, service.budget = runtime._units, rig.budget
            outcome = ToolOutcome.success(receipt={"saved": True}, model_result="old result")
            await service.outcome(held["deps"], held["admitted"], outcome, bounded_receipt(outcome))
            async with engine.begin() as conn:
                await conn.execute(insert(tables.messages).values(client_id=rig.client_id, tenant_id="t1",
                    run_id=source, idx=99, session_id=rig.session_id, segment_id=held["deps"].identity.segment_id,
                    payload=UNREADABLE, sdk_version="future"))
            fresh = await runtime._continue_fresh(source, rig.principal(), "Please continue", "fresh-crash")
            [lease] = await runtime.claim("fresh-worker", 1)
            original = Runtime._checkpoint
            async def crash(self, *args, **kwargs):
                if gap == "after_checkpoint":
                    await original(self, *args, **kwargs)
                raise StateUnavailable(commit_unknown=gap == "after_checkpoint")
            with monkeypatch.context() as fault:
                fault.setattr(Runtime, "_checkpoint", crash)
                with pytest.raises(StateUnavailable):
                    await runtime.execute(lease)
            assert len(rig.census.requests) == 1
            restarted = await rig.wired(engine, client)
            restarted._continuation_note = restarted._assembler.continuation_note
            rig.clock.advance(31)
            await restarted.recover(fresh)
            await restarted.resume(fresh, rig.principal())
            [successor] = await restarted.claim("successor", 1)
            await restarted.execute(successor)
            return fresh
    fresh = runtime_db.run(go)
    messages = runtime_db.rows("messages", "run_id=:r", {"r": fresh})
    notes = [p["content"] for row in messages for p in row["payload"]["parts"]
             if p["part_kind"] == "system-prompt" and "Fresh continuation" in p["content"]]
    assert len(notes) == 1 and "probe.write" in notes[0]
    assert len(rig.census.requests) == 2 and not rig.probe.looked
