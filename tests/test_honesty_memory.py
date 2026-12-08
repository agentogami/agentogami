"""Item 3b — a workspace build gives ``external_memory`` its store (honesty round, 2026-10-04).

The owner's answer to the G7 checkpoint, item 3b: "external_memory wires memory tools only
with memory_path (buildspec.py:395), and the compiler accepts it without one. When
external_memory is enabled (also auto-enabled), the build sets memory_path inside the
workspace by default; test that the memory tools are registered. This is the owner's
rule-6 yes for that build default."

The path is the platform's, not the design's (b14 external_memory rule C5: the owner scope is
set by the harness, never taken from model output): ``memory/client-memory.jsonl`` under the
workspace root, given to the build only, so the confirmed spec, its hash and its stored
version are unchanged (PLATFORM-CONTRACTS §2.1). The brain cannot write it; a tenant cannot
choose it.
"""

from __future__ import annotations


from pathlib import Path

import pytest

from brain.ext.workspace import AuthorityError, WorkspaceStore
from agentogami.buildspec_schema import BuildSpecError
from brain.hosted_spec import _workspace_bound_spec, _workspace_memory_path

MEMORY_TOOLS = {"remember", "recall", "forget"}


























def test_the_brain_cannot_write_the_memory_store(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create()
    with pytest.raises(AuthorityError):
        store.write_file(ws_id, "memory/client-memory.jsonl", '{"forged": true}\n', "brain")
    assert not (store._find(ws_id) / "memory").exists()


def test_a_relative_workspaces_root_keeps_the_memory_and_transcript_paths_inside_the_workspace(tmp_path, monkeypatch) -> None:
    """The path rule of the retired 'relative root still builds with its store' cases (05.73): the hosted helpers resolve a relative
    store root to paths inside the workspace, and a memory file that is a symlink out of it is refused."""
    monkeypatch.chdir(tmp_path)
    store = WorkspaceStore("workspaces")
    ws_id = store.create("acct-rel")
    memory = Path(_workspace_memory_path(store, ws_id))
    bounded = _workspace_bound_spec(store, ws_id, {"v": 1, "toggles": {"external_memory": True}}, hosted=True, public=True)
    root = (tmp_path / "workspaces" / "acct-rel" / ws_id).resolve()
    assert memory.is_relative_to(root) and Path(bounded["store_path"]).is_relative_to(root)
    outside = tmp_path / "outside.jsonl"
    outside.write_text("canary", encoding="utf-8")
    (store._find(ws_id) / "memory").mkdir(exist_ok=True)
    try:
        (store._find(ws_id) / "memory" / "client-memory.jsonl").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("file symlinks are unavailable on this platform")
    with pytest.raises(BuildSpecError):
        _workspace_memory_path(store, ws_id)
    assert outside.read_text(encoding="utf-8") == "canary"
