"""The review lane over HTTP + confirm-binding ratchets (Sprint-4/5 UI seams).

Covers the seams the Studio UI drives:

* ``GET /v1/workspaces/{id}/tools`` — the read-only approval-card projection
  (SCAFFOLD-SAFETY §5): reviewed content + the hash a confirmation binds to.
* ``POST /v1/workspaces/{id}/tools/{name}/sandbox-test`` — engine-run §4 test
  pass; FAIL-CLOSED with no provisioned tier (the gate must NOT flip).
* Existing engine registration/report/consume destinations remain tested as
  destination-only APIs. Their engine-event fixtures are not public approval proof.
* Spec builds use real model requests and authenticated kernel approval. The
  removed non-build confirmation handler's HTTP semantics belong to future 05.38.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from brain.ext.workspace import WorkspaceError, WorkspaceStore
from tests.kernel_builds import kernel_builds  # noqa: F401  (fixture)


def _sha(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


# 05.74: the HTTP helper (`_call`), the fake sandbox on the deleted `agentogami.sandbox` and the scaffold tool constants served the
# review-lane HTTP tests of the retired `ext.server` (05.73); no test here uses them, so they went with the legacy sandbox module.
# The sandbox-test route's fail-closed rule is covered by tests/test_scaffold_sandbox.py (a tier-none sandbox runs nothing and the gate does not flip).


class TestConfirmBindingRatchet:
    """Native build refusal and surviving destination consumption, without the retired HTTP action."""

    def test_stale_proposal_hash_cannot_confirm_and_corrected_kernel_intent_builds(
            self, tmp_path, kernel_builds) -> None:
        from agentogami.adapters.secrets import EnvSecretResolver
        from brain.build import BrainBuildDestination
        from agentogami.testing.brain_build import _BindOnlyHost
        from agentogami.testing.brain_designer import serving_designer
        from agentogami.testing.census.models import CensusTransport, Text, ToolCall
        from agentogami.testing.db import run_async
        from agentogami.testing.reference.act import ACT_SECRETS, REQUESTER_TOKEN, REVIEWER_TOKEN
        store = WorkspaceStore(tmp_path / "ws")
        host = _BindOnlyHost()
        ws = store.create("t1")
        spec = {"v": 1, "toggles": {}}
        store.write_file(ws, "design/proposed-spec.json", json.dumps(spec), "brain")
        builds = kernel_builds(store, host)
        destination = BrainBuildDestination(store, host, tenant_id="t1", workspace_id=ws)
        model = CensusTransport("anthropic", [
            ToolCall("brain.build_agent", {"workspace_id": ws, "spec_hash": _sha("stale")}),
            Text("Refusal observed")])
        async def refused():
            async with serving_designer(builds.settings, builds.client, model, destination=destination,
                                        secrets=EnvSecretResolver(ACT_SECRETS), products=builds.products) as rig:
                run_id = await rig.start(f"brain:{ws}", token=REQUESTER_TOKEN,
                                         request_key="stale-proposal")
                await rig.execute(run_id)
                assert await rig.approvals(run_id, token=REVIEWER_TOKEN) == []
                assert await rig.rows("SELECT * FROM operations WHERE run_id=:r", r=run_id) == []
                messages = await rig.rows("SELECT payload FROM messages WHERE run_id=:r", r=run_id)
                [returned] = [part for row in messages for part in row["payload"]["parts"]
                              if part["part_kind"] == "tool-return" and part["tool_name"] == "brain.build_agent"]
                assert "error" in json.loads(returned["content"])
        run_async(refused())
        assert store.confirmed_ref(ws, "spec") is None
        assert "spec_confirmed" not in store.status(ws)["gates"]
        assert store.status(ws)["spec_current"] is None and host.resident == set()
        # The deleted click ledger is not a kernel run idempotency API.
        built = builds.build(ws, spec, "corrected-proposal")
        assert built["agent_id"] in host.resident

    def test_review_lane_proposal_destination_removal_is_idempotent(self, tmp_path) -> None:
        """Existing engine destination only; 05.38 must restore append/approval orchestration."""
        store = WorkspaceStore(tmp_path / "ws")
        ws = store.create()
        case = {"kind": "question", "input": "q", "expected": {"answer": "a"},
                "difficulty": "easy", "privacy": "normal"}
        store.write_file(ws, "eval/proposed-case.json", json.dumps(case), "brain")
        event = store.record_user_confirmation(ws, subject="eval-case", subject_ref="engine-fixture",
                                               decision="confirm", request_id="fixture-case")
        assert store.append_golden_case(ws, case, approved_by=event["event_id"]) == "G1"
        store.consume_proposed_case(ws, event_id=event["event_id"])
        with pytest.raises(WorkspaceError):
            store.read_file(ws, "eval/proposed-case.json")
        store.consume_proposed_case(ws, event_id=event["event_id"])
        assert len(store.golden_set(ws)["cases"]) == 1


class TestEvalReportBinding:
    """The surviving destination validates the current report under its own lock."""

    def test_review_lane_report_destination_requires_a_report(self, tmp_path) -> None:
        store = WorkspaceStore(tmp_path / "ws")
        ws = store.create()
        with pytest.raises(WorkspaceError, match="no eval report"):
            store.confirm_latest_eval_report(ws, report_ref="anything", request_id="missing-report")
        assert "eval_accepted" not in store.status(ws)["gates"]

    def test_review_lane_report_destination_binds_latest_ref(self, tmp_path) -> None:
        store = WorkspaceStore(tmp_path / "ws")
        ws = store.create()
        ref = store.write_eval_report(ws, {
            "spec_version": 1, "totals": {"passed": 1, "of": 1},
            "still_failing": [], "regressions": [], "cases": []})
        with pytest.raises(WorkspaceError, match="newer report"):
            store.confirm_latest_eval_report(ws, report_ref="v1", request_id="review")
        assert store.confirmed_ref(ws, "eval-report") is None
        accepted = store.confirm_latest_eval_report(ws, report_ref=ref, request_id="review")
        assert accepted["decision"] == "confirm"
        assert store.status(ws)["gates"]["eval_accepted"]["state"] == "passed"

    def test_review_lane_report_destination_refuses_superseded_ref(self, tmp_path) -> None:
        store = WorkspaceStore(tmp_path / "ws")
        ws = store.create()
        first = store.write_eval_report(ws, {
            "spec_version": 1, "totals": {"passed": 1, "of": 1},
            "still_failing": [], "regressions": [], "cases": []})
        second = store.write_eval_report(ws, {
            "spec_version": 2, "totals": {"passed": 0, "of": 1},
            "still_failing": ["G1"], "regressions": ["G1"], "cases": []})
        assert first != second
        with pytest.raises(WorkspaceError, match="newer report"):
            store.confirm_latest_eval_report(ws, report_ref=first, request_id="old-report")
        assert "eval_accepted" not in store.status(ws)["gates"]



# Concurrent public registration serialization belonged to the retired handler.
# Direct hash/sandbox guards survive; a new thread-safe action belongs to 05.38.


