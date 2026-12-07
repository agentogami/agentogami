"""T04.63: explicit development research opt-in on the real brain composition."""
import pytest

from agentogami.testing.research_native import exercise_native_research


@pytest.mark.postgres
def test_native_brain_research_census_covers_children(pg_schema, tmp_path):
    proof = exercise_native_research(pg_schema, tmp_path)
    report = proof.census
    assert report.mismatches() == []
    assert len(report.run_ids) == 2
    assert len(report.model.http_requests) == len(report.model.attempts) == 4
    assert report.invocations == {"delegate": 1, "research_what_is_built": 1}
    assert proof.statuses == {"root": "completed", "child": "completed"}
    [child] = report.run_ids[1:]
    assert len(report.attempts_by_run[child]) == 2
    assert report.root_spend == sum(row["actual"] for row in proof.reservations
                                    if row["actual"] is not None and row["purpose"] != "child")
    assert report.child_spend[child] > 0
    assert report.root_spend > report.child_spend[child]
    # Price actual observed responses independently of the persisted ledger.
    assert {attempt.attempt_id: attempt.actual.amount for attempt in report.model.attempts} == proof.wire_costs
    assert report.root_held == report.child_held[child] == 0
    assert report.allocations[child] == ("settled", 0, 0)
    assert proof.parent.tools.modules == ("brain.kernel",)
    assert proof.parent.profile.value == "research"
    assert proof.profile_verified is True
    assert proof.plan_released


@pytest.mark.postgres
def test_native_brain_research_depth_zero_refuses_before_child_admission(pg_schema, tmp_path):
    proof = exercise_native_research(pg_schema, tmp_path, scenario="depth")
    assert len(proof.census.run_ids) == 1
    assert len(proof.census.model.http_requests) == 1
    assert proof.census.allocations == {}
    assert any("depth" in reason for reason in proof.refusals)
    # The delegate is an admitted write: its throwing callback leaves an
    # uncertain operation. Refusal must never turn into another model request.
    assert proof.statuses == {"root": "needs_reconciliation"}
    assert proof.plan_released


@pytest.mark.postgres
def test_native_brain_research_child_direct_model_and_tool_calls_are_refused(pg_schema, tmp_path):
    proof = exercise_native_research(pg_schema, tmp_path, scenario="guards")
    assert proof.census.mismatches() == []
    assert proof.direct_model_refused and proof.direct_tool_refused
    assert proof.requests_after_guard == len(proof.census.model.http_requests) == 4
    assert proof.bodies_after_guard == 2
    assert proof.plan_released


@pytest.mark.postgres
@pytest.mark.parametrize("boundary", ["gateway", "tool"])
def test_native_brain_research_census_rejects_skipped_admission(pg_schema, tmp_path, boundary):
    proof = exercise_native_research(pg_schema, tmp_path, scenario="bypass:"+boundary)
    assert proof.census.mismatches() == []
    assert proof.bypassed.mismatches(), "unadmitted real sends/bodies must be visible"
    if boundary == "gateway":
        assert proof.bypassed.model.mismatches()
        assert len(proof.bypassed.model.http_requests) == len(proof.census.model.http_requests)+1
        assert proof.bypassed.model.attempts == proof.census.model.attempts
    else:
        assert proof.bypassed.tool_mismatches
        assert proof.bypassed.invocations["research_what_is_built"] == 2
    assert proof.plan_released


@pytest.mark.postgres
@pytest.mark.parametrize("brake,requests,child_status,reason", [
    ("child_models", 3, "limit_reached", "model_requests"),
    ("root_models", 3, "limit_reached", "model_requests"),
    # Tool-count refusal still permits the counted tools-off summary.
    ("child_tools", 4, "limit_reached", "tool_calls"),
    ("root_tools", 4, "limit_reached", "tool_calls"),
    ("child_spend", 2, "limit_reached", "budget"),
])
def test_native_brain_research_limits_stop_before_unfunded_child_work(
        pg_schema, tmp_path, brake, requests, child_status, reason):
    proof = exercise_native_research(pg_schema, tmp_path, scenario="limit:"+brake)
    report = proof.census
    assert report.mismatches() == []
    assert len(report.model.http_requests) == len(report.model.attempts) == requests
    assert proof.statuses["child"] == child_status
    limited = "root" if brake == "root_models" else "child"
    assert proof.limit_reasons[limited] == reason
    if brake in ("child_tools", "root_tools", "child_spend"):
        assert report.invocations.get("research_what_is_built", 0) == 0
    assert report.root_held == 0 and all(value == 0 for value in report.child_held.values())
    assert proof.plan_released


@pytest.mark.postgres
def test_native_brain_research_root_cancellation_stops_child_real_read(pg_schema, tmp_path):
    proof = exercise_native_research(pg_schema, tmp_path, scenario="cancel")
    assert proof.real_read_returned and proof.read_cancelled
    assert proof.statuses == {"root": "cancelled", "child": "cancelled"}
    assert proof.cancel_events == {"root": 1, "child": 1}
    assert len(proof.census.model.http_requests) == 2
    assert proof.census.mismatches() == []
    assert proof.census.root_held == 0 and all(value == 0 for value in proof.census.child_held.values())
    assert proof.plan_released


@pytest.mark.postgres
@pytest.mark.parametrize("ending,status,reason,requests", [
    ("deadline", "limit_reached", "deadline", 3),
    ("failure", "failed", None, 4),
    ("failure:unbilled", "failed", None, 4),
])
def test_native_brain_research_propagates_child_timeout_and_failure_receipts(
        pg_schema, tmp_path, ending, status, reason, requests):
    proof = exercise_native_research(pg_schema, tmp_path, scenario=ending)
    assert proof.statuses == {"root": "completed", "child": status}
    assert proof.limit_reasons["child"] == reason
    assert proof.child_receipt["status"] == status
    assert proof.child_receipt["limit_reason"] == reason
    assert proof.child_receipt["child_run_id"] == proof.census.run_ids[1]
    assert len(proof.census.model.http_requests) == requests
    assert proof.census.mismatches() == []
    if ending == "deadline":
        assert proof.census.root_held == 0 and all(value == 0 for value in proof.census.child_held.values())
        assert proof.real_read_returned and proof.read_cancelled
    elif ending == "failure:unbilled":
        # (1) with the shipped brain (ebf7ce25, M4: anthropic records why its error responses are unbilled): a
        # complete error response settles at 0, so the failed child keeps no hold and the parent's allocation settles.
        assert [row for row in proof.reservations if row["actual"] is None] == []
        [child] = proof.census.run_ids[1:]
        failed = [row for row in proof.reservations if row["run_id"] == child and row["purpose"] == "main"
                  and row["actual"] == 0 and row["held"] == 0]
        assert len(failed) == 1, "the errored attempt settles at 0"
        assert proof.census.root_held == 0 and proof.census.child_held[child] == 0
        assert proof.census.allocations[child] == ("settled", 0, 0)
    else:
        # A provider error with no verified billing keeps its real hold,
        # including the child's parent allocation; terminal is not zero cost.
        [unknown] = [row for row in proof.reservations if row["actual"] is None and row["purpose"] == "main"]
        [child] = proof.census.run_ids[1:]
        assert unknown["run_id"] == child and unknown["held"] == unknown["bound"] > 0
        assert proof.census.child_held[child] == unknown["held"]
        state, held, actual = proof.census.allocations[child]
        assert state == "held" and actual is None
        assert proof.census.root_held == held > 0
    assert proof.plan_released
