"""Live defect D1: several typed note writes in ONE assistant message.

The second concurrent write to the same brain note used to raise WorkspaceError("brain records changed since
binding") out of prepare(), which dispatch records as an UNKNOWN outcome (needs_reconciliation, resume 409). Nothing
irreversible has happened before prepare, so it must be a known refusal the model can retry, and the batch must not
race at all: note writers are ordered (Hermes agent/tool_dispatch_helpers.py:_should_parallelize_tool_batch, a batch
with a writer to an overlapping path runs one call after another).
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from brain import records
from brain.bound_services import _NoteSnapshot
from brain.build_destination import BrainBuildDestination
from brain.document_tools import BrainNoteDestination
from brain.ext.workspace import WorkspaceError, WorkspaceStore
from agentogami.kernel.state import tables
from agentogami.testing.conformance.composition import migrate
from agentogami.testing.db import run_async

from tests.capabilities.test_brain_note_guards import _action
from tests.capabilities.test_brain_note_runtime import _operations, _rig


DECISION = {"line": "Keep details private", "why": "Client request", "kind": "designer-added"}
ADR = {"title": "Small design", "ladder_path": "One agent", "decision": "No retrieval",
       "alternatives_rejected": "No corpus", "left_out": "rag_quality: none - No corpus"}


async def _tool_returns(kernel, run_id):
    import json
    from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ToolReturnPart
    async with kernel.host.engine.connect() as connection:
        payloads = (await connection.execute(select(tables.messages.c.payload).where(
            tables.messages.c.run_id == run_id).order_by(tables.messages.c.idx))).scalars().all()
    history = ModelMessagesTypeAdapter.validate_json(json.dumps(payloads))
    return [(part.tool_name, str(part.content)) for message in history if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, ToolReturnPart)]


@pytest.mark.postgres
def test_parallel_note_writes_in_one_message_all_land_and_the_run_needs_no_reconciliation(pg_schema, tmp_path):
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path)
    second = {**DECISION, "line": "Reply within a day"}
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id = await rig._admit(kernel, "record the design", (
                ("design_decision", DECISION), ("write_adr", ADR), ("design_decision", second)), None)
            [lease] = await kernel.runtime.claim("parallel-notes", 1)
            await kernel.runtime.execute(lease)
            rows = await _operations(kernel, run_id)
            assert [row["status"] for row in rows] == ["succeeded"] * 3, (
                [(r["tool"], r["status"], r["reason"]) for r in rows], await _tool_returns(kernel, run_id))
            async with kernel.host.engine.connect() as connection:
                status = (await connection.execute(select(tables.runs.c.status).where(tables.runs.c.run_id == run_id))).scalar_one()
            assert str(getattr(status, "value", status)) != "needs_reconciliation"
            log = store.read_file(wid, "decision-log.md")
            assert "### D1 — Keep details private" in log and "### A1 ADR — Small design" in log and "### D2 — Reply within a day" in log
    run_async(scenario())


def test_note_writing_tools_are_ordered_so_a_batch_never_races():
    from brain import document_tools
    from agentogami.kernel.dispatch.native import sdk_tool
    from agentogami.kernel.dispatch.registry import ToolRegistry
    for name in ("record_needs", "design_decision", "write_adr", "update_briefing", "update_lessons"):
        declared = getattr(document_tools, name)
        built = sdk_tool(declared)
        assert built.sequential is True, name
        registry = ToolRegistry()
        registry.register(declared.spec, built.function)
        assert registry._requires_order(name), name


def _stale_destination(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    store.write_file(wid, "needs/user-needs.md", "- [S1] Keep private\n", "brain")
    destination = BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    return store, wid, destination


def test_stale_record_binding_is_a_known_retryable_refusal_not_an_error(tmp_path):
    store, wid, destination = _stale_destination(tmp_path)
    destination._snapshot = _NoteSnapshot(records.BrainState(needs="- [S1] Keep private"), None, (),
        destination.record_version(), True)
    first = _action(destination, "design_decision", DECISION, key="first")
    second = _action(destination, "design_decision", {**DECISION, "line": "Other"}, key="second")
    assert destination.execute(first).kind.value == "success"
    # `second` was prepared and bound before `first` landed.
    second.prepared.preconditions = destination.preconditions("design_decision")
    result = destination.execute(second)
    assert result.kind.value == "no_effect_failure"
    assert "changed" in result.model_result and "retry" in result.model_result.lower()
    assert len([e for e in store._events(wid) if e["type"] == "brain_note_written"]) == 1


@pytest.mark.parametrize("change", ["note", "needs"])
def test_stale_preconditions_are_a_known_retryable_refusal(tmp_path, change):
    store, wid, destination = _stale_destination(tmp_path)
    action = _action(destination, "design_decision", DECISION)
    if change == "note":
        store.write_file(wid, "decision-log.md", "independent note\n", "brain")
    else:
        store.write_file(wid, "needs/user-needs.md", "- [S1] Keep private\n- [S2] Faster\n", "brain")
    before = store.read_file(wid, "decision-log.md") if change == "note" else None
    result = destination.execute(action)
    assert result.kind.value == "no_effect_failure" and "retry" in result.model_result.lower()
    assert not [e for e in store._events(wid) if e["type"] == "brain_note_written"]
    if change == "note":
        assert store.read_file(wid, "decision-log.md") == before


def test_a_mismatch_found_after_the_intent_is_persisted_stays_an_unknown_workspace_error(tmp_path, monkeypatch):
    """The crash-safety invariant: once bytes may be published, a changed file is never a known refusal."""
    store, wid, destination = _stale_destination(tmp_path)
    action = _action(destination, "design_decision", DECISION)
    real_replace = store._proposal_replace
    def die(path, content):
        real_replace(path, content)
        if ".brain-notes" in path.parts:
            raise RuntimeError("worker died")
    with monkeypatch.context() as fault:
        fault.setattr(store, "_proposal_replace", die)
        with pytest.raises(RuntimeError, match="worker died"):
            destination.execute(action)
    (store._find(wid) / "decision-log.md").write_text("outside edit\n", encoding="utf-8")
    with pytest.raises(WorkspaceError) as raised:
        destination.execute(action)
    assert type(raised.value) is WorkspaceError and "outside its validated intent" in str(raised.value)


@pytest.mark.postgres
def test_an_unexpected_error_from_a_write_stays_unknown_and_its_class_and_message_are_logged(
        pg_schema, tmp_path, monkeypatch, caplog):
    """The UNCERTAIN mapping stays for anything that may follow a side effect, but it is never silent."""
    caplog.set_level("WARNING")
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path)
    def boom(self, action, **kwargs):
        raise WorkspaceError("disk exploded after the rename")
    monkeypatch.setattr(BrainNoteDestination, "execute", boom)
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id = await rig._admit(kernel, "note", (("update_briefing", {"text": "x"}),), None)
            [lease] = await kernel.runtime.claim("boom", 1)
            await kernel.runtime.execute(lease)
            [row] = await _operations(kernel, run_id)
            assert row["status"] == "unknown"
    run_async(scenario())
    assert any("WorkspaceError" in r.getMessage() and "disk exploded after the rename" in r.getMessage()
               and "update_briefing" in r.getMessage() for r in caplog.records)
