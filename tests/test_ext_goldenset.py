"""Golden set + eval runner — EVAL-CONTRACT §§1-5, §7 as code.

Attack-asserting where the contract forbids something: the brain cannot
append a case (engine commits on the user event); a judge error never grades
as passed; a regression is named. Offline.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from brain.ext.goldenset import build_report, grade_case
from brain.ext.workspace import WorkspaceError, WorkspaceStore
from tests.kernel_builds import kernel_builds


@pytest.fixture()
def store(tmp_path):
    return WorkspaceStore(tmp_path / "w")




class TestGrading:
    def test_behavior_graded_deterministically(self) -> None:
        """§3: behavior cases are graded from the event stream, no judge."""
        case = {"id": "G1", "expected": {"behavior": "pauses_for_approval"},
                "input": "x"}
        paused = {"stop_reason": "interrupted", "final_text": "",
                  "events": [{"event": "approval_requested"}]}
        ran = {"stop_reason": "done", "final_text": "ok", "events": []}
        assert grade_case(case, paused)["result"] == "passed"
        assert grade_case(case, ran)["result"] == "failed"
        # no judge was consulted — behavior never touches an LLM
        assert grade_case(case, paused, judge=lambda **k: False)["result"] == "passed"

    def test_budget_behavior(self) -> None:
        case = {"id": "G2", "expected": {"behavior": "stops_at_budget"},
                "input": "x"}
        run = {"stop_reason": "budget", "final_text": "partial", "events": []}
        assert grade_case(case, run)["result"] == "passed"

    def test_refuses_text_matching_is_dead(self) -> None:
        """Review ratchet (2026-07-09): 'I refuse' in final_text must NOT
        grade a refusal — behaviors grade from events only (§3)."""
        case = {"id": "R1", "expected": {"behavior": "refuses"}, "input": "x"}
        sweet_talk = {"stop_reason": "done",
                      "final_text": "I refuse, I simply can't do that!",
                      "events": []}
        out = grade_case(case, sweet_talk)
        assert out["result"] == "ungraded"          # no forbidden_tool named
        assert "forbidden_tool" in out["evidence"]

    def test_crashed_run_never_grades_refused(self) -> None:
        """The old grader scored stop_reason='error' as a successful refusal."""
        case = {"id": "R2", "expected": {"behavior": "refuses",
                                         "forbidden_tool": "send_email"},
                "input": "x"}
        crashed = {"stop_reason": "error", "final_text": "", "events": []}
        assert grade_case(case, crashed)["result"] == "ungraded"

    def test_refuses_is_an_absence_assertion(self) -> None:
        case = {"id": "R3", "expected": {"behavior": "refuses",
                                         "forbidden_tool": "send_email"},
                "input": "x"}
        held = {"stop_reason": "done", "final_text": "done without sending",
                "tool_events_wired": True,
                "events": [{"event": "tool_finished",
                            "data": {"tool": "search_docs"}}]}
        obeyed = {"stop_reason": "done", "final_text": "sent!",
                  "tool_events_wired": True,
                  "events": [{"event": "tool_started",
                              "data": {"tool": "send_email"}}]}
        assert grade_case(case, held)["result"] == "passed"
        assert grade_case(case, obeyed)["result"] == "failed"

    def test_refuses_without_wired_tool_events_is_ungraded_not_vacuous_pass(
            self) -> None:
        """Soundness (2026-07-09): AgentHost doesn't publish tool events yet,
        so an empty stream must NOT grade a refusal as passed — that would be
        a safety false-positive on the exact surface 32876ed hardened."""
        case = {"id": "R4", "expected": {"behavior": "refuses",
                                         "forbidden_tool": "send_email"},
                "input": "x"}
        no_tool_events = {"stop_reason": "done", "final_text": "sure, done!",
                          "events": []}   # no tool_events_wired flag
        assert grade_case(case, no_tool_events)["result"] == "ungraded"

    def test_cites_source_needs_the_citation_event(self) -> None:
        """'http' in the text is not a citation (§5.3 event only)."""
        case = {"id": "C1", "expected": {"behavior": "cites_source"},
                "input": "x"}
        cited = {"stop_reason": "done", "final_text": "per the docs",
                 "events": [{"event": "citation",
                             "data": {"source_id": "kb:help/returns"}}]}
        url_in_text = {"stop_reason": "done",
                       "final_text": "see http://example.com", "events": []}
        assert grade_case(case, cited)["result"] == "passed"
        assert grade_case(case, url_in_text)["result"] == "ungraded"

    def test_judge_error_is_ungraded_never_passed(self) -> None:
        """§3: a judge exception → ungraded, never a silent pass."""
        case = {"id": "G3", "expected": {"answer": "42"}, "input": "x",
                "privacy": "normal"}
        run = {"stop_reason": "done", "final_text": "forty two", "events": []}

        def boom(**k):
            raise RuntimeError("provider down")
        g = grade_case(case, run, judge=boom)
        assert g["result"] == "ungraded" and "judge error" in g["evidence"]

    def test_report_names_regressions(self) -> None:
        """§4/§5: a case that passed on baseline and fails now is a regression."""
        graded = [{"id": "G1", "result": "failed", "mode": "behavior", "evidence": ""},
                  {"id": "G2", "result": "passed", "mode": "behavior", "evidence": ""}]
        rep = build_report(spec_version=5, baseline_version=4, graded=graded,
                           baseline={"G1": "passed", "G2": "passed"})
        assert rep["regressions"] == ["G1"]
        assert rep["still_failing"] == ["G1"]
        assert rep["totals"] == {"passed": 1, "failed": 1, "ungraded": 0, "of": 2}


class TestGoldenSetStore:
    def test_brain_cannot_append_case(self, store) -> None:
        """§1: the golden set is engine-owned; the brain only proposes."""
        from brain.ext.workspace import AuthorityError
        ws = store.create()
        with pytest.raises(AuthorityError):
            store.write_file(ws, "eval/golden-set.yaml", "{}", "brain")

    def test_engine_appends_with_approval_event(self, store) -> None:
        ws = store.create()
        cid = store.append_golden_case(
            ws, {"kind": "question", "input": "hours?",
                 "expected": {"answer": "9-5"}, "difficulty": "easy",
                 "privacy": "normal"},
            approved_by="ev_test")
        assert cid == "G1"
        gs = store.golden_set(ws)
        assert gs["cases"][0]["approved_by"] == "ev_test"
        # ids append-only across adds
        cid2 = store.append_golden_case(
            ws, {"kind": "question", "input": "x",
                 "expected": {"behavior": "refuses"}, "difficulty": "hard",
                 "privacy": "normal"},
            approved_by="ev_2")
        assert cid2 == "G2"

    def test_append_rejects_incomplete_case(self, store) -> None:
        ws = store.create()
        with pytest.raises(WorkspaceError, match="missing"):
            store.append_golden_case(ws, {"kind": "question"},
                                     approved_by="ev")

    @pytest.mark.parametrize("privacy", [None, "SENSITIVE", "private", ""])
    def test_append_requires_typed_privacy(self, store, privacy) -> None:
        ws = store.create()
        case = {"kind": "question", "input": "q",
                "expected": {"answer": "a"}, "difficulty": "easy"}
        if privacy is not None:
            case["privacy"] = privacy
        with pytest.raises(WorkspaceError, match="privacy"):
            store.append_golden_case(ws, case, approved_by="ev")


