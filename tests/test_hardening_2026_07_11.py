"""Pre-user-test hardening (2026-07-11): the honest gaps the reports named,
each closed with an attack-asserting regression test.

1. SSE token auth — browser EventSource can't send a header; ?access_token=
   is accepted (and redacted from logs) so /events works in token mode.
2. Approval deadline on the wire — requested_at + timeout_s so the UI renders
   a REAL countdown (never hard-coded, §7.2); the deadline the server enforces.
3. Sandbox-test transcript persisted + a FAILING run records its own event
   (before: nothing, so tools_tested could never show 'failed').
4. Workspace-cumulative usage — billing survives an agent rebuild/rollback
   (the current-agent governor reset to zero on every rebuild).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path


_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from brain.ext.scaffold_sandbox import SandboxResult, SandboxTier
from brain.ext.workspace import WorkspaceStore


# --------------------------------------------------------------------------- #
# 1. SSE token auth via ?access_token=
# --------------------------------------------------------------------------- #

# Cases 1 and 2 drove the legacy `ext.server` and were retired with it in 05.73. The fakes below use the scaffold's own sandbox seam (`ext/scaffold_sandbox.py`), not the
# deleted `agentogami.sandbox`.



# --------------------------------------------------------------------------- #
# 2. approval deadline on the wire
# --------------------------------------------------------------------------- #









# --------------------------------------------------------------------------- #
# 3. sandbox report persisted + failure event
# --------------------------------------------------------------------------- #

class _FailSandbox:
    tier = SandboxTier.CONTAINER

    async def run(self, command, *, timeout_s=None):
        return SandboxResult(exit_code=1, stdout="", stderr="AssertionError: boom")


class _OkSandbox:
    tier = SandboxTier.CONTAINER

    async def run(self, command, *, timeout_s=None):
        return SandboxResult(exit_code=0, stdout="SANDBOX_TESTS_OK\n", stderr="")


_MANIFEST = {"name": "t", "version": 1, "purpose": "p", "side_effects": False,
             "secret_refs": [], "egress": [], "dependencies": [], "reads": [],
             "writes": [], "traces_to": ["S1"]}
_CODE = "def run(ctx):\n    return 1\n"
_TESTS = ("def test_happy():\n    assert callable(run)\n\n"
          "def test_rejects_bad():\n    assert True\n\n# idempotency: read-only\n")


def _events(store, ws):
    p = store._find(ws) / "events.jsonl"
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()
            if l.strip()] if p.is_file() else []


def test_failing_sandbox_records_event_and_transcript(tmp_path) -> None:
    from brain.ext.scaffold import run_sandbox_tests, scaffold_tool
    store = WorkspaceStore(tmp_path / "ws")
    ws = store.create()
    scaffold_tool(store, ws, "t", _CODE, _TESTS, _MANIFEST)
    out = asyncio.run(run_sandbox_tests(_FailSandbox(), store, ws, "t"))
    assert out["ok"] is False
    # the gate is now visibly FAILED (before this hardening a failing run
    # recorded nothing, so tools_tested could only be absent — never 'failed';
    # the fix also closes the extraction critic's 'failed gates are invisible'
    # gap). It is NOT 'passed'.
    gate = store.status(ws)["gates"].get("tools_tested")
    assert gate is not None and gate["state"] == "failed"
    # a failure event was recorded (before: nothing at all)
    types = {e.get("type") for e in _events(store, ws)}
    assert "sandbox_tests_failed" in types
    assert "sandbox_tests_passed" not in types
    # the transcript is persisted + readable (§4 'transcript attached')
    rep = store.sandbox_report(ws, "t", 1)
    assert rep is not None and rep["ok"] is False
    assert "AssertionError" in rep["stderr"]


def test_passing_sandbox_persists_report_and_lists_it(tmp_path) -> None:
    from brain.ext.scaffold import (list_scaffolded, run_sandbox_tests,
                                       scaffold_tool)
    store = WorkspaceStore(tmp_path / "ws")
    ws = store.create()
    scaffold_tool(store, ws, "t", _CODE, _TESTS, _MANIFEST)
    out = asyncio.run(run_sandbox_tests(_OkSandbox(), store, ws, "t"))
    assert out["ok"] is True and out["report"].endswith("sandbox-report.json")
    listed = list_scaffolded(store, ws)[0]
    assert listed["sandbox_report"]["ok"] is True
    assert "SANDBOX_TESTS_OK" in listed["sandbox_report"]["stdout"]


# --------------------------------------------------------------------------- #
# 4. workspace-cumulative usage across a rebuild
# --------------------------------------------------------------------------- #

def test_cumulative_usage_survives_agent_churn(tmp_path) -> None:
    """The billing-grade counter accumulates the superseded agent's spend so
    a rebuild/rollback does not reset the client's visible total to zero."""
    store = WorkspaceStore(tmp_path / "ws")
    ws = store.create()
    assert store.cumulative_usage(ws)["cost_usd"] == 0
    store.accrue_usage(ws, {"cost_usd": 0.40, "turns": 3, "prompt_tokens": 100,
                            "completion_tokens": 50, "cache_read_tokens": 0})
    store.accrue_usage(ws, {"cost_usd": 0.25, "turns": 2, "prompt_tokens": 60,
                            "completion_tokens": 30, "cache_read_tokens": 10})
    cum = store.cumulative_usage(ws)
    assert abs(cum["cost_usd"] - 0.65) < 1e-9
    assert cum["turns"] == 5 and cum["prompt_tokens"] == 160
    # tolerant of missing fields
    store.accrue_usage(ws, {"cost_usd": 0.10})
    assert abs(store.cumulative_usage(ws)["cost_usd"] - 0.75) < 1e-9
