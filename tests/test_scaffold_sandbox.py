"""The scaffold's sandbox seam is product-local (`clients/brain/src/brain/ext/scaffold_sandbox.py`).

`ext/scaffold.py` no longer imports `agentogami.sandbox` (deleted in 05.74); the seam is the scaffold's own: path
containment, the fail-closed refusing sandbox and the policy defaults. The two cases that built a backend on the
legacy `agentogami.sandbox` classes retired with that module.
"""

from __future__ import annotations

import asyncio
import ast
import os
from pathlib import Path

import pytest

from brain.ext import scaffold_sandbox as seam
from brain.ext.scaffold import ScaffoldManifest, run_sandbox_tests, sandbox_policy_for, scaffold_tool
from brain.ext.workspace import WorkspaceStore

ROOT = Path(__file__).resolve().parents[1]
TESTS = (
    "def test_happy():\n    assert callable(run)\n\n"
    "def test_rejects_bad_input():\n    '''bad input -> typed error'''\n    assert True\n"
)
MANIFEST = {
    "name": "lookup_order", "version": 1, "purpose": "Look up one order's status in the shop DB",
    "side_effects": False, "secret_refs": [], "egress": [], "dependencies": [], "reads": [], "writes": [],
    "traces_to": ["S4"],
}


def test_scaffold_imports_nothing_from_the_legacy_sandbox_module() -> None:
    tree = ast.parse((ROOT / "clients/brain/src/brain/ext/scaffold.py").read_text(encoding="utf-8"))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert "agentogami.sandbox" not in imported


def test_resolve_within_refuses_traversal_and_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "ok").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    assert seam.resolve_within(root, "ok") == Path(os.path.realpath(root / "ok"))
    with pytest.raises(seam.SandboxError, match="escapes"):
        seam.resolve_within(root, "../outside")
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("no symlinks here")
    with pytest.raises(seam.SandboxError, match="escapes"):
        seam.resolve_within(root, "link/file")


def test_refusing_sandbox_fails_closed() -> None:
    box = seam.RefusingSandbox()
    assert box.tier is seam.SandboxTier.NONE and isinstance(box, seam.Sandbox)
    with pytest.raises(seam.SandboxRequiredError):
        asyncio.run(box.run(["python", "-c", "1"]))


def test_policy_denies_egress_by_default_and_binds_the_declared_hosts() -> None:
    closed = sandbox_policy_for(ScaffoldManifest.from_dict(MANIFEST), workspace_host_path="/w")
    assert (closed.tier, closed.egress.enabled, closed.egress.allow, closed.workspace) == (
        seam.SandboxTier.CONTAINER, False, frozenset(), "/w")
    open_ = sandbox_policy_for(ScaffoldManifest.from_dict({**MANIFEST, "egress": ["api.shop.com"]}))
    assert open_.egress.enabled and open_.egress.allow == frozenset({"api.shop.com"})


class _Failing:
    tier = seam.SandboxTier.CONTAINER

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def run(self, command, *, timeout_s=None):
        raise self._error


def _scaffolded(tmp_path: Path) -> tuple[WorkspaceStore, str]:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws = store.create()
    scaffold_tool(store, ws, "lookup_order", "def run(ctx):\n    return 1\n", TESTS, MANIFEST)
    return store, ws


def test_a_sandbox_failure_is_an_infra_verdict_not_an_exception(tmp_path: Path) -> None:
    store, ws = _scaffolded(tmp_path)
    out = asyncio.run(run_sandbox_tests(_Failing(seam.SandboxError("daemon down")), store, ws, "lookup_order"))
    assert out["ok"] is False and "daemon down" in out["error"]


def test_any_other_exception_still_propagates(tmp_path: Path) -> None:
    store, ws = _scaffolded(tmp_path)
    with pytest.raises(KeyError):
        asyncio.run(run_sandbox_tests(_Failing(KeyError("bug")), store, ws, "lookup_order"))
    assert not seam.is_sandbox_error(RuntimeError("not a sandbox error"))


def test_a_sandbox_of_the_none_tier_is_refused_by_its_tier(tmp_path: Path) -> None:
    class NoneTier:
        tier = seam.SandboxTier.NONE

        async def run(self, command, *, timeout_s=None):
            raise AssertionError("a tier-none sandbox is never run")

    store, ws = _scaffolded(tmp_path)
    out = asyncio.run(run_sandbox_tests(NoneTier(), store, ws, "lookup_order"))
    assert out["ok"] is False and "no sandbox tier" in out["error"]
