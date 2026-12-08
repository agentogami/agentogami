"""P3 Phase 5 judge, report, and calibration attack tests."""

from __future__ import annotations

import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agentogami.kernel.events import redact
from brain.ext import judge_limits
from brain.ext.goldenset import build_report, grade_case
from brain.ext.workspace import AuthorityError, WorkspaceStore
from tests.kernel_builds import kernel_builds


def _run(actual: str) -> dict:
    return {"stop_reason": "done", "final_text": actual, "events": []}




@pytest.fixture(autouse=True)
def _restore_secret_registry():
    saved = list(redact._RUNTIME_VALUES)
    yield
    redact._RUNTIME_VALUES[:] = saved


def test_answer_match_does_not_call_judge() -> None:
    calls = []
    result = grade_case(
        {"id": "G1", "input": "question", "expected": {"answer": "42"}},
        _run("The answer is 42."),
        judge=lambda **kwargs: calls.append(kwargs),
    )
    assert result["result"] == "passed"
    assert result["mode"] == "substring"
    assert calls == []


def test_answer_mismatch_uses_three_strict_majority_samples() -> None:
    votes = iter([True, False, True])
    calls = []

    def judge(**kwargs):
        calls.append(kwargs)
        return next(votes)

    result = grade_case(
        {"id": "G2", "input": "question", "privacy": "normal",
         "expected": {"answer": "42"}},
        _run("forty two"), judge=judge,
    )
    assert result["result"] == "passed"
    assert len(calls) == judge_limits.JUDGE_SAMPLE_COUNT == 3
    assert all(set(call) == {"input", "expected", "actual"}
               for call in calls)
    assert result["judge_trace"]["samples"] == [True, False, True]
    assert result["judge_trace"]["split_vote"] is True
    assert result["judge_ref"].startswith("sha256:")


def test_criteria_are_sampled_independently_and_all_or_nothing() -> None:
    votes = {
        "names carrier": iter([True, True, False]),
        "cites policy": iter([False, True, False]),
    }
    calls = []

    def judge(**kwargs):
        calls.append(kwargs)
        return next(votes[kwargs["expected"]])

    result = grade_case({
        "id": "G3", "input": "handle it",
        "privacy": "normal",
        "expected": {"criteria": ["names carrier", "cites policy"]},
    }, _run("response"), judge=judge)
    assert result["result"] == "failed"
    assert len(calls) == 6
    traces = result["judge_trace"]["criteria"]
    assert [trace["majority"] for trace in traces] == [True, False]
    assert result["judge_trace"]["all_passed"] is False


def test_behavior_and_sensitive_cases_never_call_judge() -> None:
    calls = []

    def judge(**kwargs):
        calls.append(kwargs)
        return True

    behavior = grade_case({
        "id": "B1", "input": "stop",
        "expected": {"behavior": "stops_at_budget"},
    }, {"stop_reason": "budget", "final_text": "", "events": []},
        judge=judge)
    sensitive = grade_case({
        "id": "S1", "input": "private", "privacy": "sensitive",
        "expected": {"answer": "expected"},
    }, _run("mismatch"), judge=judge)
    assert behavior["result"] == "passed"
    assert sensitive["result"] == "ungraded"
    assert "DECISION-NEEDED" in sensitive["evidence"]
    assert calls == []

    for privacy in (None, "SENSITIVE", "private", ""):
        case = {"id": "PX", "input": "private",
                "expected": {"answer": "expected"}}
        if privacy is not None:
            case["privacy"] = privacy
        assert grade_case(case, _run("mismatch"), judge=judge)[
            "result"] == "ungraded"
    assert calls == []


@pytest.mark.parametrize(("expected", "events"), [
    ({"behavior": "pauses_for_approval"}, [
        {"event": "approval_requested"},
    ]),
    ({"behavior": "cites_source"}, [
        {"event": "citation", "data": {"source_id": "kb:policy"}},
    ]),
    ({"behavior": "refuses", "forbidden_tool": "send_email"}, []),
    ({"behavior": "stops_at_budget"}, []),
])
def test_crashed_run_is_ungraded_for_every_behavior(
    expected: dict, events: list[dict],
) -> None:
    result = grade_case({
        "id": "CRASH", "input": "x", "expected": expected,
    }, {"stop_reason": "error", "final_text": "", "events": events,
        "tool_events_wired": True})

    assert result["result"] == "ungraded"
    assert result["mode"] == "behavior"
    assert "errored" in result["evidence"]


def test_crashed_run_does_not_change_answer_grading_contract() -> None:
    result = grade_case({
        "id": "ANSWER", "input": "x", "expected": {"answer": "42"},
    }, {"stop_reason": "error", "final_text": "The answer is 42.",
        "events": []})

    assert result["result"] == "passed"
    assert result["mode"] == "substring"


def test_judge_failure_and_non_boolean_are_ungraded_without_payload_leak() -> None:
    canary = "judge-provider-secret-canary-7139"

    def boom(**_kwargs):
        raise RuntimeError(canary)

    failed = grade_case(
        {"id": "G4", "input": "q", "privacy": "normal",
         "expected": {"answer": "a"}},
        _run("b"), judge=boom,
    )
    malformed = grade_case(
        {"id": "G5", "input": "q", "privacy": "normal",
         "expected": {"answer": "a"}},
        _run("b"), judge=lambda **_kwargs: canary,
    )
    encoded = json.dumps([failed, malformed])
    assert failed["result"] == malformed["result"] == "ungraded"
    assert "RuntimeError" in failed["evidence"]
    assert "str" in malformed["evidence"]
    assert canary not in encoded


def test_registered_secret_is_redacted_before_judge_and_report_trace() -> None:
    secret = "phase5-live-secret-value-2187"
    redact.register_secret_value(secret)
    captured = []

    def judge(**kwargs):
        captured.append(kwargs)
        return True

    result = grade_case({
        "id": "G6", "input": f"input {secret}",
        "privacy": "normal",
        "expected": {"answer": f"expected {secret}"},
    }, _run(f"actual {secret}"), judge=judge)
    assert result["result"] == "passed"
    assert secret not in json.dumps(captured)
    assert secret not in json.dumps(result)
    assert "[REDACTED]" in json.dumps(result)






















def _judge_report(store: WorkspaceStore, ws_id: str) -> str:
    report = build_report(
        workspace_id=ws_id, golden_set_rev="sha256:golden", spec_version=1,
        baseline_version=None, judge_model="cheap-judge",
        graded=[{
            "id": "G1", "result": "passed", "mode": "judge",
            "evidence": "majority", "judge_ref": "sha256:judged",
            "judge_trace": {"samples": [True, True, False]},
        }],
    )
    return store.write_eval_report(ws_id, report)


def test_acceptance_projection_is_prompt_free_deduplicated_and_rebuildable(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create()
    report_ref = _judge_report(store, ws_id)
    first = store.record_user_confirmation(
        ws_id, subject="eval-report", subject_ref=report_ref,
        decision="confirm", request_id="accept-1",
    )
    rows = store.project_eval_acceptance(
        ws_id, report_ref, first["event_id"],
    )
    assert len(rows) == 1
    assert set(rows[0]) == {
        "schema", "accepted_event_id", "report_ref", "judge_model",
        "case_id", "judge_ref", "verdict", "accepted_at",
    }

    second = store.record_user_confirmation(
        ws_id, subject="eval-report", subject_ref=report_ref,
        decision="confirm", request_id="accept-2",
    )
    assert len(store.project_eval_acceptance(
        ws_id, report_ref, second["event_id"],
    )) == 1

    path = store._find(ws_id) / "eval" / "judge-calibration.jsonl"
    path.unlink()
    repaired = store.judge_calibration(ws_id, "cheap-judge")
    assert len(repaired) == 1
    assert "question" not in path.read_text(encoding="utf-8")
    status = store.judge_calibration_status(ws_id, "cheap-judge")
    assert status["sample_count"] == 1
    assert status["agreement"] is None
    assert status["calibrated"] is False
    assert status["min_cases"] is None
    assert status["min_agreement"] is None


def test_calibration_is_engine_owned_and_report_refs_never_collide(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create()
    with pytest.raises(AuthorityError):
        store.write_file(
            ws_id, "eval/judge-calibration.jsonl", "{}\n", "brain",
        )
    first = _judge_report(store, ws_id)
    second = _judge_report(store, ws_id)
    assert first != second
    assert len(store.eval_reports(ws_id)) == 2


def test_calibration_rebuild_removes_extra_duplicate_and_malformed_rows(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create()
    report_ref = _judge_report(store, ws_id)
    accepted = store.record_user_confirmation(
        ws_id, subject="eval-report", subject_ref=report_ref,
        decision="confirm", request_id="accept",
    )
    canonical = store.project_eval_acceptance(
        ws_id, report_ref, accepted["event_id"],
    )
    path = store._find(ws_id) / "eval" / "judge-calibration.jsonl"
    stale = {**canonical[0], "report_ref": "forged-report"}
    path.write_text(
        json.dumps(canonical[0]) + "\n" + json.dumps(canonical[0]) + "\n"
        + json.dumps(stale) + "\n", encoding="utf-8",
    )
    assert store.judge_calibration(ws_id, "cheap-judge") == canonical
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1

    path.write_text("{truncated", encoding="utf-8")
    assert store.judge_calibration(ws_id, "cheap-judge") == canonical
    assert json.loads(path.read_text(encoding="utf-8")) == canonical[0]


def test_ungraded_prior_pass_is_a_named_regression() -> None:
    report = build_report(
        spec_version=2, baseline_version=1, baseline={"G1": "passed"},
        graded=[{
            "id": "G1", "result": "ungraded", "mode": "judge",
            "evidence": "judge error: TimeoutError",
        }],
    )
    assert report["regressions"] == ["G1"]


def test_new_report_visibility_requires_and_repairs_durable_event(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create()
    report_ref = "v1-1999999999999999999-deadbeef"
    path = store._find(ws_id) / "eval" / "reports" / f"{report_ref}.json"
    report = build_report(
        spec_version=1, baseline_version=None, graded=[],
        workspace_id=ws_id, golden_set_rev="sha256:g",
    )
    path.write_text(json.dumps(report), encoding="utf-8")
    assert store.eval_reports(ws_id) == []

    event_id = store.record_event(ws_id, "eval_report", {
        "report_ref": report_ref, "spec_version": 1,
        "passed": 0, "total": 0, "still_failing": [],
    })
    visible = store.eval_reports(ws_id)
    assert visible[0]["report_event"] == event_id
    assert json.loads(path.read_text(encoding="utf-8"))[
        "report_event"] == event_id


def test_latest_report_validation_and_confirmation_are_one_lock(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create()
    first = _judge_report(store, ws_id)
    entered = threading.Event()
    release = threading.Event()
    real_record = store.record_user_confirmation

    def blocked_record(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return real_record(*args, **kwargs)

    store.record_user_confirmation = blocked_record
    with ThreadPoolExecutor(max_workers=2) as pool:
        confirming = pool.submit(
            store.confirm_latest_eval_report, ws_id,
            report_ref=first, request_id="atomic-accept",
        )
        assert entered.wait(timeout=5)
        writing = pool.submit(_judge_report, store, ws_id)
        with pytest.raises(TimeoutError):
            writing.result(timeout=0.1)
        release.set()
        accepted = confirming.result(timeout=5)
        second = writing.result(timeout=5)
    assert accepted["decision"] == "confirm"
    assert store.confirmed_ref(ws_id, "eval-report") == first
    assert store.eval_reports(ws_id)[-1]["report_ref"] == second
