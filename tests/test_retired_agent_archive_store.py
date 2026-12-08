"""Durable retired-agent archive repository regressions.

These tests are store-only. Server/AgentHost integration deliberately lands in
a separate unit after the in-flight prepare/activate patch stabilizes.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from brain.ext.workspace import (
    AuthorityError,
    WorkspaceError,
    WorkspaceStore,
)


def _spec(label: str) -> dict:
    return {"v": 1, "toggles": {}, "system_prompt": label}


def _workspace(store: WorkspaceStore, account: str = "acct_a") -> dict:
    ws_id = store.create(account)
    old_spec = _spec("old")
    successor_spec = _spec("successor")
    old_version = store.write_spec_version(ws_id, old_spec)
    successor_version = store.write_spec_version(ws_id, successor_spec)
    store.set_current(ws_id, old_version, reason="build")
    store.set_client_agent(ws_id, "agent/../../old")
    return {
        "ws_id": ws_id,
        "account": account,
        "old_agent": "agent/../../old",
        "successor": "agent-successor",
        "old_spec": old_spec,
        "old_version": old_version,
        "successor_version": successor_version,
    }


def _transcript(marker: str = "hello") -> list[dict]:
    return [
        {"role": "user", "parts": [
            {"kind": "text", "text": marker},
        ]},
        {"role": "assistant", "parts": [
            {"kind": "text", "text": "reply"},
        ]},
    ]


def _stage(store: WorkspaceStore, state: dict, marker: str = "hello") -> str:
    return store.prepare_agent_archive(
        state["ws_id"],
        agent_id=state["old_agent"],
        successor_agent_id=state["successor"],
        successor_spec_version=state["successor_version"],
        resolved=state["old_spec"],
        transcript=_transcript(marker),
        usage={"cost_usd": 0.25, "turns": 2, "prompt_tokens": 7},
        usage_durable=True,
        reason="superseded by confirmed rebuild",
    )


def _switch(store: WorkspaceStore, state: dict) -> None:
    store.set_current(
        state["ws_id"], state["successor_version"], reason="build")
    store.set_client_agent(state["ws_id"], state["successor"])


def _commit(store: WorkspaceStore, state: dict, marker: str = "hello") -> dict:
    token = _stage(store, state, marker)
    _switch(store, state)
    return store.commit_agent_archive(state["ws_id"], token)


def _archive_dir(store: WorkspaceStore, state: dict) -> Path:
    digest = hashlib.sha256(state["old_agent"].encode()).hexdigest()
    return (store._find(state["ws_id"]) / "transcripts" / "archives"
            / f"a_{digest}")


def test_stage_is_hidden_and_commit_is_successor_gated_and_idempotent(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    state = _workspace(store)
    token = _stage(store, state)

    descriptors, faults = store.list_agent_archives()
    assert descriptors == [] and faults == []
    with pytest.raises(WorkspaceError, match="intended successor"):
        store.commit_agent_archive(state["ws_id"], token)

    _switch(store, state)
    descriptor = store.commit_agent_archive(state["ws_id"], token)
    assert descriptor == store.commit_agent_archive(state["ws_id"], token)
    assert descriptor["agent_id"] == state["old_agent"]
    assert descriptor["account_id"] == state["account"]
    assert descriptor["workspace_id"] == state["ws_id"]
    assert "resolved" not in descriptor and "usage" not in descriptor
    assert "commit_token" not in descriptor

    archive_dir = _archive_dir(store, state)
    assert archive_dir.is_dir()
    assert state["old_agent"] not in str(archive_dir)
    assert not any(p.name.startswith(".pending-")
                   for p in archive_dir.parent.iterdir())
    assert store.abort_agent_archive(state["ws_id"], token) is False

    metadata = store.agent_archive(state["ws_id"], state["old_agent"])
    assert metadata["resolved"] == state["old_spec"]
    assert metadata["usage"] == {
        "cost_usd": 0.25,
        "prompt_tokens": 7,
        "completion_tokens": 0,
        "cache_read_tokens": 0,
        "turns": 2,
    }
    assert "commit_token" not in metadata
    assert store.agent_archive_transcript(
        state["ws_id"], state["old_agent"]) == _transcript()


def test_recovery_aborts_uncommitted_and_finalizes_committed_switch(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    state = _workspace(store)
    first = _stage(store, state, "not committed")

    recovered = store.recover_agent_archives(state["ws_id"])
    assert recovered == {
        "finalized": [], "aborted": 1, "pending": 0, "faults": [],
    }
    assert store.abort_agent_archive(state["ws_id"], first) is False

    second = _stage(store, state, "committed")
    _switch(store, state)
    recovered = store.recover_agent_archives(state["ws_id"])
    assert len(recovered["finalized"]) == 1
    assert recovered["aborted"] == 0
    assert recovered["pending"] == 0 and recovered["faults"] == []
    assert store.commit_agent_archive(
        state["ws_id"], second) == recovered["finalized"][0]
    assert store.agent_archive_transcript(
        state["ws_id"], state["old_agent"]
    )[0]["parts"][0]["text"] == "committed"


def test_recovery_exposes_unresolved_pending_fault_for_switch_fence(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    state = _workspace(store)
    archive_root = (_archive_dir(store, state).parent)
    canary = "pending-name-secret-canary"
    malformed = archive_root / f".pending-{canary}"
    malformed.mkdir(parents=True)

    recovered = store.recover_agent_archives(state["ws_id"])

    assert recovered["finalized"] == [] and recovered["aborted"] == 0
    assert recovered["pending"] == 1
    assert recovered["faults"] == [{
        "workspace_id": state["ws_id"],
        "archive_ref": ".pending",
        "error_type": "WorkspaceError",
    }]
    assert canary not in json.dumps(recovered)
    assert malformed.is_dir()


def test_archive_is_write_once_even_if_old_binding_is_restored(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    state = _workspace(store)
    _commit(store, state)
    store.set_current(state["ws_id"], state["old_version"], reason="rollback")
    store.set_client_agent(state["ws_id"], state["old_agent"])

    with pytest.raises(WorkspaceError, match="already has a committed archive"):
        _stage(store, state, "rewritten history")
    assert store.agent_archive_transcript(
        state["ws_id"], state["old_agent"]) == _transcript()


def test_prepare_derives_owner_and_refuses_wrong_binding_or_spec(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    state = _workspace(store)

    bad = dict(state)
    bad["old_agent"] = "not-current"
    with pytest.raises(WorkspaceError, match="currently bound"):
        _stage(store, bad)

    bad = dict(state)
    bad["old_spec"] = _spec("forged")
    with pytest.raises(WorkspaceError, match="current immutable spec"):
        _stage(store, bad)

    other = _workspace(store, "acct_b")
    _commit(store, state)
    with pytest.raises(KeyError):
        store.agent_archive(other["ws_id"], state["old_agent"])


def test_archive_tree_is_engine_owned_through_public_write_surface(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    state = _workspace(store)
    rel = "transcripts/archives/forged/metadata.json"

    with pytest.raises(AuthorityError):
        store.write_file(state["ws_id"], rel, "{}", "brain")
    with pytest.raises(AuthorityError):
        store.write_file(state["ws_id"], rel, "{}", "tools")
    assert not (store._find(state["ws_id"]) / rel).exists()


def test_corrupt_metadata_isolated_from_healthy_archive_listing(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    healthy = _workspace(store, "acct_a")
    broken = _workspace(store, "acct_b")
    _commit(store, healthy, "healthy-marker")
    _commit(store, broken, "broken-marker")
    canary = "metadata-secret-canary-8f33"
    (_archive_dir(store, broken) / "metadata.json").write_text(
        json.dumps({"canary": canary}), encoding="utf-8")

    descriptors, faults = store.list_agent_archives()
    assert [item["workspace_id"] for item in descriptors] == [
        healthy["ws_id"]]
    assert len(faults) == 1
    assert canary not in json.dumps(faults)
    assert store.agent_archive_transcript(
        healthy["ws_id"], healthy["old_agent"]
    )[0]["parts"][0]["text"] == "healthy-marker"


def test_invalid_archive_name_is_not_reflected_in_fault(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    state = _workspace(store)
    canary = "archive-name-secret-canary"
    invalid = _archive_dir(store, state).parent / canary
    invalid.mkdir(parents=True)

    descriptors, faults = store.list_agent_archives()

    assert descriptors == []
    assert faults == [{
        "workspace_id": state["ws_id"],
        "archive_ref": "<invalid>",
        "error_type": "WorkspaceError",
    }]
    assert canary not in json.dumps(faults)


def test_transcript_payload_is_lazy_and_hash_checked_on_read(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    state = _workspace(store)
    _commit(store, state)
    transcript_path = _archive_dir(store, state) / "transcript.json"
    transcript_path.write_text(
        json.dumps({"secret": "transcript-canary"}), encoding="utf-8")

    descriptors, faults = store.list_agent_archives()
    assert len(descriptors) == 1 and faults == []
    assert store.agent_archive(
        state["ws_id"], state["old_agent"])["resolved"] == state["old_spec"]
    with pytest.raises(WorkspaceError, match="hash mismatch"):
        store.agent_archive_transcript(
            state["ws_id"], state["old_agent"])


def test_canonical_archive_symlink_is_never_followed(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    state = _workspace(store)
    archive_dir = _archive_dir(store, state)
    archive_dir.parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "metadata.json").write_text(
        '{"secret":"outside-canary"}', encoding="utf-8")
    try:
        os.symlink(outside, archive_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable on this host")

    descriptors, faults = store.list_agent_archives()
    assert descriptors == [] and len(faults) == 1
    assert "outside-canary" not in json.dumps(faults)
    with pytest.raises(WorkspaceError, match="not trusted"):
        store.agent_archive(state["ws_id"], state["old_agent"])


def test_cross_workspace_archive_copy_fails_owner_validation(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    source = _workspace(store, "acct_a")
    target = _workspace(store, "acct_b")
    _commit(store, source)
    copied = _archive_dir(store, target)
    copied.parent.mkdir(parents=True)
    shutil.copytree(_archive_dir(store, source), copied)

    descriptors, faults = store.list_agent_archives()
    assert [item["workspace_id"] for item in descriptors] == [
        source["ws_id"]]
    assert len(faults) == 1
    with pytest.raises(WorkspaceError, match="owner binding"):
        store.agent_archive(target["ws_id"], target["old_agent"])
