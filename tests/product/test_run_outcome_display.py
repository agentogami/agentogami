"""T05.11: exercise real TypeScript presentation against kernel contracts."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

from agentogami.contracts import LimitReason, RunStatus, TERMINAL_RUN_STATUSES


ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "ui/src/runOutcome.ts"


def _node(expression: str) -> object:
    assert MODULE.exists(), "shared RunStatus/reason presentation mapping is missing"
    script = (
        f"import * as outcomes from {json.dumps(MODULE.as_uri())};\n"
        f"console.log(JSON.stringify({expression}));"
    )
    result = subprocess.run(
        ["node", "--experimental-strip-types", "--input-type=module", "-e", script],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def test_every_run_status_has_one_label() -> None:
    expected = {
        "admitted": "Working", "running": "Working",
        "waiting_approval": "Waiting for approval",
        "interrupted": "Interrupted: resume, or send new input",
        "needs_reconciliation": "Needs review: an action's outcome is unknown",
        "completed": "Done", "limit_reached": "Stopped: reason unavailable",
        "failed": "Failed", "cancelled": "Stopped by you",
    }
    assert set(expected) == {status.value for status in RunStatus}
    actual = _node("Object.fromEntries(Object.keys(outcomes.RUN_LABELS).map(status => "
                   "[status, outcomes.runOutcome(status).text]))")
    assert actual == expected
    reasons = {
        "budget": "budget limit", "model_requests": "model request limit",
        "tool_calls": "tool call limit", "active_time": "active time limit",
        "deadline": "deadline reached", "depth": "delegation depth limit",
        "context": "context limit", "denials": "policy denial limit",
        "no_progress": "no progress",
    }
    assert set(reasons) == {reason.value for reason in LimitReason}
    actual_reasons = _node("Object.fromEntries(Object.keys(outcomes.LIMIT_LABELS).map(reason => "
                           "[reason, outcomes.runOutcome('limit_reached', {reason}).text]))")
    assert actual_reasons == {key: f"Stopped: {label}" for key, label in reasons.items()}


def test_run_outcome_preserves_partial_output_and_unknown_actions() -> None:
    cases = ["limit_reached", "failed", "cancelled", "needs_reconciliation"]
    actual = _node(f"{json.dumps(cases)}.map(status => outcomes.runOutcome(status, {{"
                   "reason: 'budget', output: 'discarded final', partial: {text: 'work so far'}, "
                   "unresolvedOperations: ['op-lost']}))")
    for result in actual:
        assert result["content"] == {"text": "work so far"}
        assert result["unresolvedOperations"] == ["op-lost"]
        assert result["saved"] is False
    assert actual[2]["text"] == "Stopped by you"
    assert _node("outcomes.runOutcome('completed', {output: 'answer', partial: 'draft'}).content") == "answer"
    assert _node("outcomes.runOutcome('failed', {partial: false}).content") is False
    assert _node("outcomes.runOutcome('future_status').text") == "Unknown run status: future_status"
    assert _node("outcomes.runOutcome('limit_reached', {reason: 'future_limit'}).text") == "Stopped: future_limit"


def test_run_outcome_saved_requires_terminal_result_get() -> None:
    statuses = [status.value for status in RunStatus]
    actual = _node(f"{json.dumps(statuses)}.map(status => ['local', 'stream', 'result_get'].map("
                   "source => outcomes.runOutcome(status, {source}).saved))")
    assert actual == [[False, False, status in TERMINAL_RUN_STATUSES] for status in RunStatus]


def test_legacy_and_admin_outcomes_do_not_invent_durable_state() -> None:
    legacy = {"stop_reason": "done", "status": "ok", "partial": False,
              "final_text": "answer", "committed": True}
    result = _node(f"outcomes.legacyOutcome({json.dumps(legacy)})")
    assert result["text"] == "Done — finished normally"
    assert result["content"] == "answer"
    assert result["saved"] is False
    assert _node("outcomes.legacyTurnNotes({stop_reason: 'budget', partial: true, committed: false})") == [
        "Stopped at a budget limit — partial answer", "Save failed — this answer was NOT stored",
    ]
    assert _node("outcomes.eventOutcome({stage: 'build', committed: true})") is None
    result = _node("outcomes.eventOutcome({status: 'cancelled', partial: 'draft', unresolved_operations: ['op-lost']})")
    assert result["text"] == "Stopped by you"
    assert result["content"] == "draft"
    assert result["unresolvedOperations"] == ["op-lost"]
    assert result["saved"] is False
    assert _node("outcomes.eventOutcome({stop_reason: 'error', status: 'save_failed'}).text") == "Something failed — partial work"


def test_outcome_surfaces_use_shared_presentation_without_saved_shortcuts() -> None:
    # 05.16 ports Studio to the same canonical native result as RunConsole.
    for screen in ("RunConsole", "Studio"):
        source = (ROOT / f"ui/src/screens/{screen}.tsx").read_text(encoding="utf-8")
        assert re.search(r"import\s*\{\s*runOutcome\s*\}\s*from\s*['\"]\.\./runOutcome['\"]", source)
        assert "runOutcome(data.status," in source
        assert "outcome.saved &&" in source
        assert re.search(r"source:\s*['\"]result_get['\"]", source)
        assert 'committed === true &&' not in source
    # 05.29 replaces the legacy operator event feed with owned-agent links.
    # It must not invent a durable run outcome; the executable eventOutcome
    # matrix above remains for actual event presentation callers.
    admin = (ROOT / "ui/src/screens/AdminConsole.tsx").read_text(encoding="utf-8")
    assert "homeClient.read(signal)" in admin
    assert "agent.workspace_id)}/agent/design`" in admin
    assert "{agent.name}" in admin
    assert "Saved" not in admin
