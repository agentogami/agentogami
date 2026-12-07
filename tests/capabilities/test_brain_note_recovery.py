"""05.17: reopen the actual WorkspaceStore at every document commit edge."""
import hashlib
import json

import pytest

from brain.ext.workspace import WorkspaceError, WorkspaceStore


def _write(store, wid, *, key="one", rel="decision-log.md", text="first\n", expected=None):
    write = getattr(store, "write_brain_note", None)
    assert callable(write), "05.17 requires a durable same-key document write"
    return write(wid, rel, key, binding=["design_decision", "1", f"brain:workspace:{wid}:{rel}"],
        args={"text": text}, preconditions={"note_hash": expected},
        prepare=lambda old: ((old or "") + text, "decision landed on the canvas"))


@pytest.mark.parametrize("phase", ["intent", "snapshot", "replacement", "receipt", "after_receipt"])
def test_brain_note_crash_reopen_never_duplicates_append_or_replays_over_newer_note(tmp_path, monkeypatch, phase):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    store.write_file(wid, "decision-log.md", "old\n", "brain")
    expected = "sha256:" + hashlib.sha256(b"old\n").hexdigest()
    real_replace, real_record = store._proposal_replace, store.record_event
    fired = []
    def replace(path, content):
        result = real_replace(path, content)
        if not fired and ((phase == "intent" and ".brain-notes" in path.parts)
            or (phase == "snapshot" and ".versions" in path.parts)
            or (phase == "replacement" and path.name == "decision-log.md")):
            fired.append(True)
            raise RuntimeError("worker died at note commit edge")
        return result
    def record(ws, kind, payload=None, **kw):
        if kind == "brain_note_written" and not fired and phase == "receipt":
            fired.append(True)
            raise RuntimeError("worker died at note commit edge")
        result = real_record(ws, kind, payload, **kw)
        if kind == "brain_note_written" and not fired and phase == "after_receipt":
            fired.append(True)
            raise RuntimeError("worker died at note commit edge")
        return result
    with monkeypatch.context() as fault:
        fault.setattr(store, "_proposal_replace", replace)
        fault.setattr(store, "record_event", record)
        with pytest.raises(RuntimeError, match="worker died"):
            _write(store, wid, expected=expected)
    restarted = WorkspaceStore(tmp_path)
    first = _write(restarted, wid, expected=expected)
    assert restarted.read_file(wid, "decision-log.md") == "old\nfirst\n"
    newer_hash = "sha256:" + hashlib.sha256(b"old\nfirst\n").hexdigest()
    _write(restarted, wid, key="two", text="second\n", expected=newer_hash)
    assert _write(restarted, wid, expected=expected) == first
    assert restarted.read_file(wid, "decision-log.md") == "old\nfirst\nsecond\n"
    assert len([e for e in restarted._events(wid) if e["type"] == "brain_note_written"]) == 2
    assert len(list((restarted._find(wid) / ".versions/decision-log.md").glob("*.md"))) == 2
    with pytest.raises(WorkspaceError, match="different"):
        _write(restarted, wid, text="changed\n", expected=expected)


def test_brain_note_pending_intent_fences_same_file_but_not_another_document(tmp_path, monkeypatch):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    real_replace = store._proposal_replace
    def die(path, content):
        real_replace(path, content)
        if ".brain-notes" in path.parts:
            raise RuntimeError("worker died")
    with monkeypatch.context() as fault:
        fault.setattr(store, "_proposal_replace", die)
        with pytest.raises(RuntimeError, match="worker died"):
            _write(store, wid)
    with pytest.raises(WorkspaceError, match="pending recovery"):
        _write(store, wid, key="another")
    with pytest.raises(WorkspaceError, match="pending recovery"):
        store.write_file(wid, "decision-log.md", "clobber", "brain")
    _write(store, wid, key="briefing", rel="progress-briefing.md", text="independent\n")
    assert store.read_file(wid, "progress-briefing.md") == "independent\n"
    with pytest.raises(WorkspaceError, match="owned"):
        store.write_file(wid, ".brain-notes/forged.json", "{}", "brain")
    _write(store, wid)
    assert store.read_file(wid, "decision-log.md") == "first\n"


@pytest.mark.parametrize("damage", ["checksum", "oversize", "intervening", "precondition"])
def test_brain_note_incomplete_or_changed_evidence_refuses_without_second_effect(tmp_path, monkeypatch, damage):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    with monkeypatch.context() as fault:
        fault.setattr(store, "record_event", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("worker died")))
        with pytest.raises(RuntimeError, match="worker died"):
            _write(store, wid)
    assert not [e for e in store._events(wid) if e["type"] == "brain_note_written"]
    path = store._find(wid) / "decision-log.md"
    journal = store._brain_note_journal(wid, "decision-log.md")
    if damage == "checksum":
        intent = json.loads(journal.read_bytes())
        intent["result"] = "forged partial result"
        journal.write_text(json.dumps(intent), encoding="utf-8")
    elif damage == "oversize":
        with journal.open("wb") as stream:
            stream.truncate(12 * 2 * 1024 * 1024 + 1024 * 1024 + 1)
    elif damage == "intervening":
        path.write_text("unrelated content\n", encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(WorkspaceError):
        _write(WorkspaceStore(tmp_path), wid, expected="sha256:" + "a" * 64 if damage == "precondition" else None)
    assert path.read_bytes() == before
    assert not [e for e in store._events(wid) if e["type"] == "brain_note_written"]


@pytest.mark.parametrize("alias", ["needs", ".brain-notes"])
def test_brain_note_fixed_paths_refuse_contained_directory_aliases(tmp_path, alias):
    import os
    import subprocess
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    root = store._find(wid).resolve()
    target = root / "aliased-note"
    target.mkdir()
    source = root / alias
    assert source.resolve().is_relative_to(root) and target.resolve().is_relative_to(root)
    if source.exists():
        # Existing scaffold needs directory is empty or contains starter files;
        # move within this test's explicit isolated workspace, never discard it.
        moved = root / "original-needs"
        assert moved.resolve().is_relative_to(root)
        source.rename(moved)
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(source), str(target)], check=True, capture_output=True)
    else:
        source.symlink_to(target, target_is_directory=True)
    with pytest.raises(WorkspaceError, match="alias"):
        _write(store, wid, rel="needs/user-needs.md")
    assert list(target.iterdir()) == []


def test_brain_note_corrupt_completed_receipt_never_returns_forged_acknowledgement(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    _write(store, wid)
    events = store._events(wid)
    receipt = next(e for e in events if e["type"] == "brain_note_written")
    receipt["payload"]["model_result"] = "forged acknowledgement"
    (store._find(wid) / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    with pytest.raises(WorkspaceError, match="receipt"):
        _write(WorkspaceStore(tmp_path), wid)
    assert store.read_file(wid, "decision-log.md") == "first\n"
