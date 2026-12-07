"""05.17: reuse actual workspace ownership and p9 reference/bound guards."""
from types import SimpleNamespace

import pytest

from brain import limits
from brain.build_destination import BrainBuildDestination
from brain.document_tools import BrainNoteDestination
from brain.ext.workspace import WorkspaceError, WorkspaceStore


def _action(destination, name, args, *, key="note"):
    return SimpleNamespace(idempotency_key=key, prepared=SimpleNamespace(tool=name, tool_version="1",
        resource_key=destination.resource(name), args=args, preconditions=destination.preconditions(name)))


def test_brain_note_guards_stable_needs_current_client_refs_and_an_optional_left_out(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    args = {"statements": 'Private replies\n PRIVATE  replies\nFaster replies (supersedes: S1)'}
    result = destination.execute(_action(destination, "record_needs", args))
    assert result.model_result == "recorded S1, S2 (skipped 1 already-recorded)"
    repeated = destination.execute(_action(destination, "record_needs", args, key="same-words"))
    assert repeated.model_result == "nothing new — 3 statement(s) already recorded with stable ids; do not re-record them"
    assert store.read_file(wid, "needs/user-needs.md") == "- [S1] Private replies\n- [S2] Faster replies (supersedes: S1)\n"
    result = destination.execute(_action(destination, "design_decision",
        {"line": "Use retrieval", "why": "Client asked", "kind": "you-said", "traces_to": "S1"}, key="bad-ref"))
    assert result.kind.value == "no_effect_failure" and "replaced by S2" in result.model_result
    assert not (store._find(wid) / "decision-log.md").exists()
    # Left_out is a free note, never a precondition: a line naming an id that is not in the needs is kept as written.
    result = destination.execute(_action(destination, "write_adr", {"title": "Minimal", "ladder_path": "One agent", "decision": "No retrieval",
        "alternatives_rejected": "No corpus", "left_out": "rag_quality: S999 - missing"}, key="bad-adr"))
    assert result.kind.value == "success" and result.model_result == "ADR A1 recorded"
    assert "- left out: rag_quality: S999 — missing\n" in store.read_file(wid, "decision-log.md")


@pytest.mark.parametrize("change", ["resource", "owner", "stale_note", "stale_needs"])
def test_brain_note_binding_owner_or_precondition_change_never_commits(tmp_path, change):
    store = WorkspaceStore(tmp_path)
    from agentogami.contracts import Principal
    principal = Principal(client_id="notes", tenant_id="t1", subject_id="owner", kind="user", scopes={"workspace.notes"})
    wid = store.create("t1", principal=("notes", "t1", "owner"))
    store.write_file(wid, "needs/user-needs.md", "- [S1] Keep private\n", "brain")
    destination = BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid, principal=principal, budget_ceiling=1.0))
    action = _action(destination, "design_decision", {"line": "Private", "why": "Client", "kind": "you-said", "traces_to": "S1"})
    if change == "resource":
        other = store.create("t1")
        action.prepared.resource_key = f"brain:workspace:{other}:decision-log.md"
    elif change == "owner":
        # Real status replacement simulates current ownership changing after preparation.
        import json
        status = store.status(wid)
        status["principal"]["subject_id"] = "other-owner"
        store._proposal_replace(store._find(wid) / "status.json", json.dumps(status))
    elif change == "stale_note":
        store.write_file(wid, "decision-log.md", "independent note\n", "brain")
    else:
        store.write_file(wid, "needs/user-needs.md", "- [S1] Keep private\n- [S2] Faster replies\n", "brain")
    before = (store._find(wid) / "decision-log.md").read_bytes() if change == "stale_note" else None
    if change in ("stale_note", "stale_needs"):
        # Found before any intent: a known no-effect refusal the model retries (live defect D1), never an unknown outcome.
        result = destination.execute(action)
        assert result.kind.value == "no_effect_failure" and "Retry" in result.model_result
    else:
        with pytest.raises(WorkspaceError):
            destination.execute(action)
    assert not [e for e in store._events(wid) if e["type"] == "brain_note_written"]
    path = store._find(wid) / "decision-log.md"
    assert (path.read_bytes() if path.exists() else None) == before


def test_brain_note_new_briefing_uses_existing_p9_size_cap_before_any_intent(tmp_path):
    from pydantic import ValidationError
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    with pytest.raises(ValidationError):
        destination.execute(_action(destination, "update_briefing", {"text": "x" * (limits.BRAIN_BRIEFING_MAX_CHARS + 1)}))
    assert not (store._find(wid) / ".brain-notes").exists()
    assert not (store._find(wid) / "progress-briefing.md").exists()


def test_brain_note_native_callback_refuses_naked_destination_deps(tmp_path):
    from brain.document_tools import update_briefing
    from agentogami.testing.db import run_async
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    action = _action(destination, "update_briefing", {"text": "unverified"})
    with pytest.raises(WorkspaceError, match="verified current Work"):
        run_async(update_briefing.fn(action, SimpleNamespace(deps=destination)))
    assert not (store._find(wid) / ".brain-notes").exists()
    assert not (store._find(wid) / "progress-briefing.md").exists()


def test_brain_note_over_long_fields_are_refused_before_any_intent(tmp_path):
    """Per-field caps (records.FIELD_CAPS) keep one entry from being a paragraph; the schema refuses before any
    intent, so the 16 KiB aggregate argument bound below it can no longer be reached through these tools."""
    from pydantic import ValidationError
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    args = {key: "\u2003" * 4000 for key in ("title", "ladder_path", "decision", "alternatives_rejected", "traces_to", "left_out")}
    with pytest.raises(ValidationError) as refused:
        destination.execute(_action(destination, "write_adr", args))
    assert "title is 4,000 characters; the limit is 120" in str(refused.value) and "Nothing was written" in str(refused.value)
    assert not (store._find(wid) / ".brain-notes").exists()
    assert not (store._find(wid) / "decision-log.md").exists()


def test_brain_note_accumulated_document_cap_is_known_no_effect_before_any_intent(tmp_path):
    from brain.ext.workspace import _MAX_FILE
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    old = "x" * (_MAX_FILE - 16)
    store.write_file(wid, "decision-log.md", old, "brain")
    result = destination.execute(_action(destination, "design_decision",
        {"line": "new", "why": "new", "kind": "designer-added"}))
    assert result.kind.value == "no_effect_failure" and "bounded record limit" in result.model_result
    assert store.read_file(wid, "decision-log.md") == old
    assert not (store._find(wid) / ".brain-notes").exists()
    assert not [e for e in store._events(wid) if e["type"] == "brain_note_written"]
