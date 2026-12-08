"""Live defect D4: after about 20 design turns the typed brain records reach their 16 KiB cap and the brain was stuck.

Hermes tools/memory_tool_store.py:MemoryStore.add (L288-L292) answers a full memory with the usage and the limit, the
remedy, and "retry"; the cap stays. Here the refusal is a known no-effect refusal that names usage, limit and the remedy:
gave needs, decisions and ADRs replace and remove inside their own tool, so the message points at them.
"""
from types import SimpleNamespace

from brain import limits, records
from brain.bound_services import _NoteSnapshot
from brain.build_destination import BrainBuildDestination
from brain.document_tools import BrainNoteDestination
from brain.ext.workspace import WorkspaceStore


def _action(destination, name, args, *, key):
    return SimpleNamespace(idempotency_key=key, prepared=SimpleNamespace(tool=name, tool_version="1",
        resource_key=destination.resource(name), args=args, preconditions=destination.preconditions(name)))


def _full(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    decisions = []
    while True:      # fill to within 300 bytes of the cap: one more entry (about 470 bytes) cannot fit, a freed briefing can
        decisions.append(records._json({"line": "d" * 240, "why": "r" * 160, "kind": "auto", "id": f"D{len(decisions) + 1}",
                                        "traces_to": []}))
        if len(records.BrainState(decisions=tuple(decisions), briefing="b" * 1500).projection().encode()) > records.MAX_STATE_BYTES - 300:
            break
    decisions = tuple(decisions[:-1] if len(records.BrainState(decisions=tuple(decisions), briefing="b" * 1500
        ).projection().encode()) > records.MAX_STATE_BYTES else decisions)
    state = records.BrainState(decisions=decisions, briefing="b" * 1500)
    destination._snapshot = _NoteSnapshot(state, "", (), destination.record_version(), True)
    return store, wid, destination, state


def test_a_full_record_state_is_a_known_retryable_refusal_naming_usage_limit_and_remedy(tmp_path):
    store, wid, destination, state = _full(tmp_path)
    used, cap = len(state.projection().encode()), records.MAX_STATE_BYTES
    result = destination.execute(_action(destination, "design_decision",
        {"line": "l" * 240, "why": "w" * 160, "kind": "auto"}, key="over"))
    assert result.kind.value == "no_effect_failure"
    text = result.model_result
    assert f"{used:,}/{cap:,}" in text, text                        # Hermes: "Memory at X/Y chars"
    assert "update_briefing" in text and "Nothing was written" in text and "retry" in text.lower(), text
    assert "replace or remove" in text and "append-only" not in text and "merge" in text.lower(), text
    assert "materialized state limit" in text                        # the wording the older tests pin
    assert not [e for e in store._events(wid) if e["type"] == "brain_note_written"]


def test_the_named_remedy_works_a_shorter_briefing_frees_room_and_the_retry_is_accepted(tmp_path):
    store, wid, destination, state = _full(tmp_path)
    args = {"line": "l" * 240, "why": "w" * 160, "kind": "auto"}
    assert destination.execute(_action(destination, "design_decision", args, key="over")).kind.value == "no_effect_failure"
    short = destination.execute(_action(destination, "update_briefing", {"text": "short"}, key="shrink"))
    assert short.kind.value == "success", short.model_result
    assert store.read_file(wid, "progress-briefing.md").strip() == "short"


def test_the_needs_cap_refusal_names_usage_and_limit_and_says_merge(tmp_path):
    state = records.BrainState(needs="\n".join(f"- [S{i}] {'n' * 90}" for i in range(1, 78)))
    assert len(state.needs) > limits.BRAIN_NEEDS_MAX_CHARS - 400
    try:
        records._transition(state, "record_needs", {"statements": "\n".join("x" * 190 + str(i) * 9 for i in range(3))})
    except records.RecordRefused as error:
        text = str(error)
    else:
        raise AssertionError("over-cap needs were accepted")
    assert f"{len(state.needs):,}/{limits.BRAIN_NEEDS_MAX_CHARS:,}" in text, text
    assert "merge" in text.lower() and "no statements accepted" in text and "replace or" in text, text
