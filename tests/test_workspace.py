"""Workspace store + streams — the PLATFORM-CONTRACTS §9 acceptance tests.

Executable forms of contract tests T1–T4 and T6–T8 (T5 lands with run-stream
SSE). Each test cites its contract section. Offline, loopback only.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agentogami.buildspec_schema import BuildSpecError
from brain.hosted_spec import _compile_workspace_proposal
import brain.ext.workspace as workspace_module
from brain.ext.workspace import AuthorityError, WorkspaceError, WorkspaceStore


@pytest.fixture()
def store(tmp_path):
    return WorkspaceStore(tmp_path / "workspaces")




def _call(method, url, payload=None, headers=None):
    data = json.dumps(payload or {}).encode() if method in ("POST", "PUT") else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json",
                                          **(headers or {})})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


class TestAuthority:
    def test_t1_brain_write_to_status_refused_and_recorded(self, store) -> None:
        """T1 (§2.2): out-of-authority write → refused + authority_violation."""
        ws = store.create()
        with pytest.raises(AuthorityError):
            store.write_file(ws, "status.json", "{}", "brain")
        events, _ = store.hub.read(f"ws:{ws}", 0, timeout=0.1)
        assert any(e["event"] == "authority_violation"
                   and e["data"]["path"] == "status.json" for e in events)
        # spec files are engine-owned too (T6 companion)
        with pytest.raises(AuthorityError):
            store.write_file(ws, "design/spec/v1.json", "{}", "tools")


    def test_t2_needs_write_cannot_produce_user_confirmed(self, store) -> None:
        """T2 (§4.2): a narrative write cannot establish human confirmation."""
        ws = store.create()
        # writing needs (brain authority) does NOT set the gate
        store.write_file(ws, "needs/user-needs.md", "- [S1] answer customer emails\n", "brain")
        assert "needs_confirmed" not in store.status(ws)["gates"]

    def test_t3_statement_renumber_rejected(self, store) -> None:
        """T3 (§3.3): [Sn] ids are append-only; supersede, never renumber."""
        ws = store.create()
        store.write_file(ws, "needs/user-needs.md",
                         "- [S1] a\n- [S2] b\n", "brain")
        with pytest.raises(WorkspaceError, match="may not be deleted"):
            store.write_file(ws, "needs/user-needs.md",
                             "- [S1] a\n- [S3] c\n", "brain")   # S2 vanished
        # appending + superseding is fine
        store.write_file(ws, "needs/user-needs.md",
                         "- [S1] a\n- [S2] b\n- [S3] b, revised (supersedes: S2)\n",
                         "brain")

    def test_t7_dirty_cascade_on_statement_change(self, store) -> None:
        """T7 (§4.3): statement added → design/build/eval dirty + event."""
        ws = store.create()
        store.write_file(ws, "needs/user-needs.md", "- [S1] a\n", "brain")
        st = store.status(ws)
        assert st["dirty"]["design"] and st["dirty"]["build"] and st["dirty"]["eval"]
        events, _ = store.hub.read(f"ws:{ws}", 0, timeout=0.1)
        assert any(e["event"] == "dirty_cascade" for e in events)


class TestSpecVersions:
    def test_t6_immutable_versions_and_rollback_pointer(self, store) -> None:
        """T6 (§6): vN write-once via typed method; rollback = pointer flip."""
        ws = store.create()
        n1 = store.write_spec_version(ws, {"v": 1, "enabled_cards": ["skills"]})
        n2 = store.write_spec_version(ws, {"v": 1, "enabled_cards": []})
        assert (n1, n2) == (1, 2)
        store.set_current(ws, 2, reason="build")
        store.set_current(ws, 1, reason="rollback")
        st = store.status(ws)
        assert st["spec_current"] == 1
        assert st["dirty"]["eval"] is True          # §6.3: eval re-runs
        assert store.spec_version(ws, 2)["enabled_cards"] == []   # untouched
        # no public write path can touch a spec file (immutability)
        with pytest.raises(AuthorityError):
            store.write_file(ws, "design/spec/v1.json", "{}", "brain")

    def test_t8_rollback_refused_on_deregistered_tool(self, store) -> None:
        """T8 (§6.3): versioned-set integrity — fix text names the tool."""
        ws = store.create()
        store.write_spec_version(
            ws, {"v": 1, "registered_tools": [
                {"name": "lookup_order", "version": 1}]})
        store.write_spec_version(ws, {"v": 1, "registered_tools": []})
        store.set_current(ws, 2, reason="build")
        # registry no longer carries lookup_order v1 (typed engine write —
        # the registry is machine truth, review M4)
        store.write_tool_registry(ws, {"lookup_order": {"version": 2}})
        with pytest.raises(WorkspaceError, match="lookup_order"):
            store.set_current(ws, 1, reason="rollback")


class TestReviewFixes:
    def test_workspace_ids_are_reserved_globally_across_store_instances(
        self, tmp_path, monkeypatch,
    ) -> None:
        # create() and its atomic status write both use uuid4; the second
        # store first receives the already-reserved workspace ID, then retries.
        values = iter([
            "a" * 32, "f" * 32,
            "a" * 32, "b" * 32, "e" * 32,
        ])
        monkeypatch.setattr(
            workspace_module.uuid, "uuid4",
            lambda: SimpleNamespace(hex=next(values)),
        )
        root = tmp_path / "shared-workspaces"
        first_store = WorkspaceStore(root)
        second_store = WorkspaceStore(root)

        first = first_store.create("acct-a")
        second = second_store.create("acct-b")

        assert first == "ws_aaaaaaaaaaaa"
        assert second == "ws_bbbbbbbbbbbb"
        assert first_store.status(first)["user_id"] == "acct-a"
        assert second_store.status(second)["user_id"] == "acct-b"

    def test_fault_aware_scan_counts_missing_status_not_platform_state(
        self, store,
    ) -> None:
        missing = store.create("acct-missing")
        healthy = store.create("acct-healthy")
        (store.root / "acct-missing" / missing / "status.json").unlink()
        (store.root / ".platform" / "admin-ops").mkdir(
            parents=True, exist_ok=True)

        rows, unavailable = store.list_readable()

        assert [row["workspace_id"] for row in rows] == [healthy]
        assert unavailable == 1
        assert store.count_workspace_locations("acct-missing") == 1

    def test_oversized_sparse_status_isolated_before_read_and_startup(
        self, store,
    ) -> None:
        oversized = store.create("acct-oversized")
        healthy = store.create("acct-healthy")
        status_path = (
            store.root / "acct-oversized" / oversized / "status.json")
        with status_path.open("wb") as stream:
            stream.truncate(workspace_module._MAX_STATUS_BYTES + 1)

        rows, unavailable = store.list_readable()
        statuses, faults = store.list_rehydration_statuses()

        assert [row["workspace_id"] for row in rows] == [healthy]
        assert unavailable == 1
        assert [row["workspace_id"] for row in statuses] == [healthy]
        assert faults == [{
            "workspace_id": oversized,
            "error_type": "WorkspaceError",
        }]
        assert status_path.stat().st_size == \
            workspace_module._MAX_STATUS_BYTES + 1
        with pytest.raises(WorkspaceError, match="1 MiB"):
            store.status(oversized)

    def test_engine_cannot_write_status_past_read_ceiling(self, store) -> None:
        ws_id = store.create("acct-bounded")
        status_path = store.root / "acct-bounded" / ws_id / "status.json"
        before = status_path.read_bytes()

        with pytest.raises(WorkspaceError, match="1 MiB"):
            store.record_built(
                ws_id, "sha256:oversized",
                {"receipt": "x" * workspace_module._MAX_STATUS_BYTES},
            )

        assert status_path.read_bytes() == before
        assert store.status(ws_id)["built_specs"] == {}

    """Sprint-1+2 review — regression tests, one per finding."""

    def test_record_event_cannot_forge_user_confirmed(self, store) -> None:
        """M (2nd reviewer): record_event is guarded — user_confirmed has ONE
        producer at the store API layer, not just by convention."""
        ws = store.create()
        with pytest.raises(WorkspaceError, match="record_user_confirmation"):
            store.record_event(ws, "user_confirmed", subject="needs")
        assert "needs_confirmed" not in store.status(ws)["gates"]

    def test_statement_text_immutable_in_place(self, store) -> None:
        """M (2nd reviewer): same id, changed text → refused (not just ids)."""
        ws = store.create()
        store.write_file(ws, "needs/user-needs.md", "- [S1] original\n", "brain")
        with pytest.raises(WorkspaceError, match="rewritten in place"):
            store.write_file(ws, "needs/user-needs.md", "- [S1] changed\n", "brain")
        # a superseding NEW statement is fine
        store.write_file(ws, "needs/user-needs.md",
                         "- [S1] original\n- [S2] changed (supersedes: S1)\n",
                         "brain")

    def test_engine_internal_paths_not_forgeable(self, store) -> None:
        """M4: the audit log, snapshots, and tool registry are engine-owned —
        no public write can forge them."""
        ws = store.create()
        for path, auth in [("events.jsonl", "brain"),
                           (".versions/x.md", "brain"),
                           ("tools/registry.json", "tools"),
                           ("confirmations.json", "brain")]:
            with pytest.raises(AuthorityError):
                store.write_file(ws, path, "{}", auth)

    def test_status_write_is_atomic(self, store) -> None:
        """M6: no .tmp litter, file always parseable after a write."""
        ws = store.create()
        store.set_stage(ws, "design")
        d = store._find(ws)
        assert json.loads((d / "status.json").read_text())["stage"] == "design"
        assert not list(d.glob(".*tmp*"))

    def test_relative_root_resolves(self, tmp_path, monkeypatch) -> None:
        """low: a store rooted at a relative path still contains paths."""
        monkeypatch.chdir(tmp_path)
        s = WorkspaceStore("rel-workspaces")     # relative root
        ws = s.create()
        s.write_file(ws, "needs/user-needs.md", "- [S1] x\n", "brain")
        assert "[S1]" in s.read_file(ws, "needs/user-needs.md")


class TestConfirmIdempotency:
    """M1/M2/M3: the confirm→build seam builds exactly once."""

    def _ws_with_proposal(self, base):
        _, out = _call("POST", f"{base}/v1/workspaces")
        ws = out["workspace_id"]
        return ws


    def _good_hash(self, store, ws):
        import hashlib
        content = store.read_file(ws, "design/proposed-spec.json")
        return "sha256:" + hashlib.sha256(content.encode()).hexdigest()





    def test_confirmation_ledger_persists(self, store) -> None:
        """M8: a fresh store over the same dir still deduplicates."""
        ws = store.create()
        store.record_user_confirmation(ws, subject="needs", subject_ref="x",
                                       decision="confirm", request_id="rp")
        reborn = WorkspaceStore(store.root)
        assert reborn.recall_result(ws, "rp") is not None   # from disk


class TestConfirmBuild:

    def test_invalid_proposed_spec_is_refused_with_fix(self, store) -> None:
        ws = store.create()
        store.write_file(ws, "design/proposed-spec.json",
                         json.dumps({"v": 1, "toggles": {"code_mode": True}}),
                         "brain")
        before = store.status(ws)
        with pytest.raises(BuildSpecError, match="sandbox"):
            _compile_workspace_proposal(store, ws, store.read_file(ws, "design/proposed-spec.json"), hosted=False)
        assert store.status(ws) == before
