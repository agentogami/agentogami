"""Sprint 5 — lifecycle: spec-diff artifact + endpoints, rollback, docs-on-stage
re-resolve (PLATFORM-CONTRACTS §6, §4.3; TURNKEY §3).

Rollback (T6/T8) is covered in test_workspace; this adds the re-resolve DIFF
(§6.4): a spoken change → v(N)→v(N+1) with an added/removed/changed-cards diff
artifact, the endpoints that serve it, and the docs-on-stage dirty cascade.
Offline, stdlib-only.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agentogami.buildspec_schema import resolve, spec_diff
from brain.ext.workspace import WorkspaceStore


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


# --------------------------------------------------------------------------- #
# §6.4 — the pure diff
# --------------------------------------------------------------------------- #

def test_spec_diff_added_removed_changed() -> None:
    old = resolve({"v": 1, "toggles": {"skills": True},
                   "dials": {"max_turns": 50}})
    new = resolve({"v": 1, "toggles": {"rag_quality": True},
                   "dials": {"max_turns": 80}, "system_prompt": "new"})
    d = spec_diff(old, new, evidence={"driven_by": "ev_9"})
    assert "rag_quality" in d["cards"]["added"]
    assert "skills" in d["cards"]["removed"]
    assert {"key": "max_turns", "from": 50, "to": 80} in d["dials"]["changed"]
    assert d["system_prompt_changed"] is True
    assert d["evidence"] == {"driven_by": "ev_9"}


def test_spec_diff_identical_is_empty() -> None:
    s = resolve({"v": 1, "toggles": {"skills": True}})
    d = spec_diff(s, s)
    assert d["cards"] == {"added": [], "removed": []}
    assert d["dials"]["changed"] == []
    assert d["system_prompt_changed"] is False


# --------------------------------------------------------------------------- #
# store artifact round-trip
# --------------------------------------------------------------------------- #

def test_write_and_read_spec_diff(store) -> None:
    ws = store.create()
    rid = store.write_spec_diff(ws, 1, 2, {"cards": {"added": ["rag_quality"],
                                                     "removed": []}})
    assert rid == "v1-v2"
    got = store.spec_diff(ws, 1, 2)
    assert got["from"] == 1 and got["to"] == 2
    assert got["cards"]["added"] == ["rag_quality"]
    assert store.list_spec_diffs(ws) == ["v1-v2"]
    # engine-authored: the diff dir is engine-owned, brain can't write it
    from brain.ext.workspace import AuthorityError
    with pytest.raises(AuthorityError):
        store.write_file(ws, "design/spec-diffs/v1-v2.json", "{}", "brain")


# --------------------------------------------------------------------------- #
# a spoken change → rebuild → diff, over the wire
# --------------------------------------------------------------------------- #





# --------------------------------------------------------------------------- #
# §4.3 / TURNKEY §3 — docs-on-stage re-resolve
# --------------------------------------------------------------------------- #

def test_system_prompt_edit_marks_design_dirty(store) -> None:
    """Editing the system prompt after it exists = a requirement change →
    design + build dirty (drives the re-resolve diff UX)."""
    ws = store.create()
    store.write_file(ws, "design/system-prompt.md", "v1 prompt", "brain")
    # first write shouldn't cascade (nothing built yet / no prior):
    assert store.status(ws)["dirty"]["design"] is False
    store.write_file(ws, "design/system-prompt.md", "v2 prompt EDITED", "brain")
    dirty = store.status(ws)["dirty"]
    assert dirty["design"] is True and dirty["build"] is True


def test_identical_rewrite_does_not_dirty(store) -> None:
    ws = store.create()
    store.write_file(ws, "design/system-prompt.md", "same", "brain")
    store.write_file(ws, "design/system-prompt.md", "same", "brain")
    assert store.status(ws)["dirty"]["design"] is False
