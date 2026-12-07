"""P83 (golden shop G6 run 2): two `record_connection_need` calls in one assistant message raced on connections.md.

The second one found the note changed since it was prepared (`_BrainNoteChanged`, raised BEFORE any intent exists), the
destination let it escape, and dispatch recorded an UNKNOWN outcome: needs_reconciliation, a 409 resolve_first that only an
operator's reconcile cleared. The write now retries in place against the current note (bounded), and what it cannot settle
is still a known refusal, never an unknown outcome. A write that may have published bytes is never retried (I7).
"""
import json
from types import SimpleNamespace

import pytest

from brain.build_destination import BrainBuildDestination
from brain.connection_destination import BrainConnectionDestination
from brain.connection_destination import _CHANGED_NOTE_TRIES
from brain.ext.workspace import WorkspaceError, WorkspaceStore, _BrainNoteChanged

KEY = {"service": "Shop consumer key", "ref": "woo-key", "kind": "http", "scope": "Read the shop's orders"}
SECRET = {"service": "Shop consumer secret", "ref": "woo-secret", "kind": "http", "scope": "Read the shop's orders"}
THIRD = {"service": "Orders database", "ref": "orders-db", "kind": "mysql", "scope": "Read order totals",
         "destination": {"host": "db.example.com", "port": 3306, "database": "orders", "schema": "orders", "driver": "mysql"}}


def _destination(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    return store, wid, BrainConnectionDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))


def _action(destination, need, key):
    """What dispatch hands the destination: prepared (and its preconditions read) before ANY call of the batch executed."""
    return SimpleNamespace(idempotency_key=key, prepared=SimpleNamespace(
        tool="record_connection_need", tool_version="1", resource_key=destination.resource(), args=dict(need),
        preconditions=destination.preconditions(), model_dump=lambda mode="json": {"args": dict(need)}))


def _receipts(store, wid):
    return [event["payload"] for event in store._events(wid) if event["type"] == "brain_note_written"]


def test_two_calls_prepared_together_both_land_with_no_unknown_outcome(tmp_path):
    store, wid, destination = _destination(tmp_path)
    first, second, third = (_action(destination, need, key) for need, key in ((KEY, "k1"), (SECRET, "k2"), (THIRD, "k3")))
    outcomes = [destination.execute(action) for action in (first, second, third)]   # no exception: nothing for dispatch to call uncertain
    assert [outcome.kind.value for outcome in outcomes] == ["success"] * 3, [outcome.model_result for outcome in outcomes]
    note = store.read_file(wid, "connections.md")
    assert all(f'"ref": "{ref}"' in note for ref in ("woo-key", "woo-secret", "orders-db")), note
    assert [json.loads(outcome.model_result)["credential_card"]["ref"] for outcome in outcomes] == ["woo-key", "woo-secret", "orders-db"]
    assert len(_receipts(store, wid)) == 3 and len({r["operation_key"] for r in _receipts(store, wid)}) == 3


def test_the_detected_conflict_leaves_nothing_behind_so_the_retry_cannot_double_write(tmp_path):
    """Why retrying is safe: the stale-note check runs before any intent, snapshot, note byte or receipt exists for the key."""
    store, wid, destination = _destination(tmp_path)
    first, second = _action(destination, KEY, "k1"), _action(destination, SECRET, "k2")
    assert destination.execute(first).kind.value == "success"
    stale = second.prepared
    with pytest.raises(_BrainNoteChanged):
        store.write_brain_note(wid, "connections.md", "k2", binding=["record_connection_need", "1", stale.resource_key],
            args=dict(stale.args), preconditions=dict(stale.preconditions), prepare=lambda old: (old + "x", "r"))
    intent = store._brain_note_intent(wid, "connections.md")      # the journal keeps the LAST completed write (k1)
    assert intent is None or intent["key"] == "k1", "no intent was persisted for the refused key"
    assert [r["operation_key"] for r in _receipts(store, wid)] == ["k1"], "no receipt for the refused key"
    assert "x" not in store.read_file(wid, "connections.md")
    # the same call, retried in place, lands once
    assert destination.execute(second).kind.value == "success"
    assert [r["operation_key"] for r in _receipts(store, wid)] == ["k1", "k2"]


def test_a_resend_of_a_retried_write_is_answered_from_its_receipt_and_writes_nothing(tmp_path):
    """The retry keeps the write's request digest (its ORIGINAL preconditions), so dispatch's recovery re-send with the same key
    finds the receipt instead of failing as 'different arguments or preconditions' or writing a second block."""
    store, wid, destination = _destination(tmp_path)
    first, second = _action(destination, KEY, "k1"), _action(destination, SECRET, "k2")
    destination.execute(first)
    landed = destination.execute(second)
    before = store.read_file(wid, "connections.md")
    again = destination.execute(second)
    assert again.kind.value == "success" and again.receipt == landed.receipt
    assert store.read_file(wid, "connections.md") == before and len(_receipts(store, wid)) == 2


def test_a_note_that_keeps_moving_ends_as_a_known_refusal_after_a_bounded_number_of_tries(tmp_path, monkeypatch):
    store, wid, destination = _destination(tmp_path)
    action, calls = _action(destination, KEY, "k1"), []
    real = store.write_brain_note

    def moving(*args, **kwargs):
        calls.append(kwargs.get("current_preconditions"))
        store.write_file(wid, "connections.md", (store.read_file(wid, "connections.md") if (store._find(wid) / "connections.md").exists() else "")
                         + f"moved {len(calls)}\n", "brain")   # another writer lands every time
        return real(*args, **kwargs)
    monkeypatch.setattr(store, "write_brain_note", moving)
    outcome = destination.execute(action)
    assert outcome.kind.value == "no_effect_failure" and "Retry this same write now" in outcome.model_result
    assert len(calls) == _CHANGED_NOTE_TRIES == 3, "bounded"
    assert not _receipts(store, wid) and store._brain_note_intent(wid, "connections.md") is None, "nothing was journaled or acknowledged"


def test_a_refusal_that_is_not_about_a_moved_note_is_not_retried(tmp_path, monkeypatch):
    store, wid, destination = _destination(tmp_path)
    action, calls = _action(destination, KEY, "k1"), []

    def refuses(*args, **kwargs):
        calls.append(1)
        raise _BrainNoteChanged("brain needs changed since preparation")    # nothing about the note itself moved
    monkeypatch.setattr(store, "write_brain_note", refuses)
    outcome = destination.execute(action)
    assert outcome.kind.value == "no_effect_failure" and len(calls) == 1


def test_a_write_that_may_have_published_bytes_is_never_retried_blindly(tmp_path, monkeypatch):
    """I7: after the intent is persisted a changed note is an UNKNOWN outcome (WorkspaceError), as before; the retry loop only
    ever answers the check that runs before any intent."""
    store, wid, destination = _destination(tmp_path)
    action = _action(destination, KEY, "k1")
    real_replace = store._proposal_replace

    def die(path, content):
        real_replace(path, content)
        if ".brain-notes" in path.parts:
            raise RuntimeError("worker died after the intent")
    with monkeypatch.context() as fault:
        fault.setattr(store, "_proposal_replace", die)
        with pytest.raises(RuntimeError, match="worker died"):
            destination.execute(action)
    (store._find(wid) / "connections.md").write_text("an outside edit\n", encoding="utf-8")
    calls = []
    real = store.write_brain_note
    monkeypatch.setattr(store, "write_brain_note", lambda *a, **k: calls.append(1) or real(*a, **k))
    with pytest.raises(WorkspaceError) as raised:
        destination.execute(action)
    assert type(raised.value) is WorkspaceError and "outside its validated intent" in str(raised.value)
    assert len(calls) == 1, "not retried"
    assert (store._find(wid) / "connections.md").read_text(encoding="utf-8") == "an outside edit\n"


def test_a_crash_after_the_intent_completes_on_the_resend_without_a_second_block(tmp_path, monkeypatch):
    store, wid, destination = _destination(tmp_path)
    first, second = _action(destination, KEY, "k1"), _action(destination, SECRET, "k2")
    destination.execute(first)                       # `second` is now stale: its retry writes the intent, then the worker dies
    real_replace = store._proposal_replace

    def die(path, content):
        real_replace(path, content)
        if ".brain-notes" in path.parts:
            raise RuntimeError("worker died after the intent")
    with monkeypatch.context() as fault:
        fault.setattr(store, "_proposal_replace", die)
        with pytest.raises(RuntimeError, match="worker died"):
            destination.execute(second)
    restarted = BrainConnectionDestination(BrainBuildDestination(WorkspaceStore(tmp_path), None, tenant_id="t1", workspace_id=wid))
    assert restarted.execute(second).kind.value == "success"
    note = WorkspaceStore(tmp_path).read_file(wid, "connections.md")
    assert note.count('"ref": "woo-secret"') == 1 and note.count('"ref": "woo-key"') == 1
