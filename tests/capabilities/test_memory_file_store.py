"""04.65 file publication crash point, retained provenance and Windows bytes."""
import json
import os
import stat

import pytest

from agentogami.contracts import Principal
from brain.ext.workspace import WorkspaceError, WorkspaceStore


def test_memory_file_publication_fsyncs_and_preserves_exact_newlines(tmp_path, monkeypatch):
    principal = Principal(client_id="c", tenant_id="t", subject_id="u", kind="user", scopes=set())
    store = WorkspaceStore(tmp_path)
    synced = []
    original = os.fsync

    def sync(fd):
        synced.append(stat.S_ISREG(os.fstat(fd).st_mode))
        return original(fd)

    monkeypatch.setattr(os, "fsync", sync)
    content = "\ufefffirst\r\nsecond\r\n"
    result = store.memory_commit(principal, "user", "note.md", content, expected_version=None,
        key="one", run_id="run-1", check=lambda: None)
    assert sum(synced) >= 3, "bytes, provenance and manifest must be fsynced before acknowledgement"
    assert store.memory_read(principal, "user", "note.md")["content"] == content
    replay = store.memory_commit(principal, "user", "note.md", content, expected_version=None,
        key="one", run_id="later-run", check=lambda: None)
    assert replay == result and replay["run_id"] == "run-1"
    root = store._memory_root(principal, "user")
    assert len(list((root / "revisions").glob("*.md"))) == 1


def test_memory_file_crash_before_manifest_keeps_old_revision_and_no_receipt(tmp_path, monkeypatch):
    from brain.ext import workspace
    principal = Principal(client_id="c", tenant_id="t", subject_id="u", kind="user", scopes=set())
    store = WorkspaceStore(tmp_path)
    first = store.memory_commit(principal, "user", "note.md", "original", expected_version=None,
        key="first", run_id="run-1", check=lambda: None)
    original = workspace._atomic_write

    def crash(path, text, **kwargs):
        if path.name == "index.json":
            raise OSError("crash before publication")
        return original(path, text, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(workspace, "_atomic_write", crash)
        with pytest.raises(OSError, match="crash before publication"):
            store.memory_commit(principal, "user", "note.md", "changed", expected_version=first["version"],
                key="second", run_id="run-2", check=lambda: None)
    assert store.memory_read(principal, "user", "note.md")["content"] == "original"
    root = store._memory_root(principal, "user")
    assert "second" not in json.loads((root / "index.json").read_text())["receipts"]
    second = store.memory_commit(principal, "user", "note.md", "changed", expected_version=first["version"],
        key="second", run_id="run-2", check=lambda: None)
    assert second["previous"] == first["version"]
    for row in (first, second):
        retained = json.loads((root / "revisions" / (row["version"] + ".json")).read_text())
        assert retained["run_id"] == row["run_id"] and retained["person"] == "u"
    with pytest.raises(WorkspaceError, match="revision changed"):
        store.memory_commit(principal, "user", "note.md", "stale", expected_version=first["version"],
            key="third", run_id="run-3", check=lambda: None)


def test_memory_index_cannot_turn_revision_metadata_into_an_os_path(tmp_path):
    principal = Principal(client_id="c", tenant_id="t", subject_id="u", kind="user", scopes=set())
    store = WorkspaceStore(tmp_path)
    store.memory_commit(principal, "user", "note.md", "outside", expected_version=None,
        key="first", run_id="run-1", check=lambda: None)
    root = store._memory_root(principal, "user")
    (root / "escape.md").write_text("outside", encoding="utf-8")
    index = json.loads((root / "index.json").read_text())
    index["files"]["note.md"]["version"] = "../escape"
    (root / "index.json").write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(WorkspaceError, match="memory index refused"):
        store.memory_read(principal, "user", "note.md")
