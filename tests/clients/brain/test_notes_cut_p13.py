"""At prompt p13 the brain's notes are stored cut or fitted, never refused for their form;
at p12 (`cut=False`, the rollback) every refusal stays. Pure functions; the journeys through the kernel are
tests/hosts/test_notes_cut_journey.py (p13) and tests/hosts/test_record_needs_refusal_journey.py (p12)."""
import json

import pytest

from brain import designer_ops as ops
from brain import records
from brain.lessons import LESSONS_CAP, fit_lessons, validate_lessons
from brain.project_record import TRIED_CAP, WHY_CAP, ProjectRefused, apply_update
from tests.clients.brain.test_needs_refusal_named import LONG_248, LONG_300, SHORT

DAY = "2026-11-23"


def test_cut_text_keeps_whole_sentences_or_words_and_says_what_was_left_out():
    kept, rest = records.cut_text(LONG_300, 240)
    assert len(kept) <= 240 and kept.endswith(records.CUT_MARK) and rest and LONG_300.startswith(kept[:-1])
    assert records.cut_text(SHORT, 240) == (SHORT, "")
    words = " ".join(["word"] * 100)
    kept, rest = records.cut_text(words, 240)
    assert kept[:-1].split() == ["word"] * len(kept[:-1].split()) and len(kept) <= 240


def test_needs_over_the_limit_are_cut_and_the_call_lands_where_it_was_refused():
    raw = "\n".join([LONG_248, SHORT, LONG_300])
    with pytest.raises(records.RecordRefused):   # p12: the whole call is refused
        records._transition(records.BrainState(needs="- [S1] Purpose."), "record_needs", {"statements": raw})
    cut, notes = records.cut_statements(raw)
    assert [line.split(" was ")[0] for line in notes] == ["Statement 1 of 3", "Statement 3 of 3"]
    changed, ack = records._transition(records.BrainState(needs="- [S1] Purpose."), "record_needs", {"statements": cut})
    assert ack["refs"] == ["S2", "S3", "S4"] and all(len(item) <= 240 for item in json.loads(cut))
    assert records.cut_statements(SHORT) == (SHORT, []), "a call within the limit is passed on as it was"


def test_a_why_entry_and_a_tried_line_over_their_limits_are_stored_cut_only_at_p13():
    why = {"section": "why", "text": "We read the price list first. " * 15, "kind": "designer-added"}
    tried = {"section": "tried", "text": "tried: " + "counting leads " * 25 + "; result: 12; dropped: wrong list"}
    for args in (why, tried):
        with pytest.raises(ProjectRefused):
            apply_update(None, args, p12=True, today=DAY)
    notes, said = apply_update(None, why, p12=True, today=DAY, cut=True)
    assert "stored cut" in said and len(json.loads(notes)["why"][0]["text"]) <= WHY_CAP
    notes, said = apply_update(None, tried, p12=True, today=DAY, cut=True)
    line = json.loads(notes)["tried"][0]
    assert "stored cut" in said and sum(len(line[key]) for key in ("tried", "result", "dropped")) <= TRIED_CAP
    assert line["result"] == "12" and line["dropped"] == "wrong list", "the longest part is cut first"


def test_unverified_evidence_is_never_stored_and_at_p13_the_line_is_kept_without_it():
    args = {"section": "tried", "text": "tried: a count; result: 12; dropped: wrong list", "evidence": "eval-made-up"}
    with pytest.raises(ProjectRefused):
        apply_update(None, args, p12=True, today=DAY)
    notes, said = apply_update(None, args, p12=True, today=DAY, cut=True)
    assert json.loads(notes)["tried"][0]["evidence"] is None and "stored without evidence" in said
    notes, _ = apply_update(None, args, p12=True, today=DAY, cut=True, evidence=("evaluation", "e1"))
    assert json.loads(notes)["tried"][0]["evidence"] == {"kind": "evaluation", "id": "e1"}, "only the host's own lookup is stored"


def test_a_plan_with_no_current_step_is_stored_at_p13_and_refused_at_p12():
    args = {"section": "now", "text": "done: read the rules\ndone: drafted"}
    with pytest.raises(ProjectRefused):
        apply_update(None, args, p12=True, today=DAY)
    notes, said = apply_update(None, args, p12=True, today=DAY, cut=True)
    assert json.loads(notes)["now"] == args["text"] and "stored as written, though the plan has no current step" in said


def test_lessons_are_fitted_to_their_form_and_limit():
    text, notes = fit_lessons("- Read the price list first — prices change\nAsk once about the database\n"
                              "- Read the price list first — again\n")
    assert validate_lessons(text) == text and text.count("Read the price list first") == 1
    assert "- Ask once about the database — reason not given" in text and notes
    long = "\n".join(f"- Rule {n} keeps the agent short — answers stay readable" for n in range(80))
    text, notes = fit_lessons(long)
    assert len(text) <= LESSONS_CAP and validate_lessons(text) == text and "left out" in notes[-1]


CASES = (("a" * 64, "What are your opening hours?"), ("b" * 64, "Can I return a sale item?"))


def _test_op(text):
    return ops.OpsRequest.model_validate({"ops": [{"op": "set_guardrail", "setting": "budget_per_run", "value": 0.5,
                                                   "why": "answers ran over budget", "evidence": {"kind": "test", "text": text}}]})


@pytest.mark.parametrize("named, expected", [("can i return a sale item", "b" * 64), ("Case 1 failed on the hours", "a" * 64),
                                             ("#2", "b" * 64), ("test number 2: tone", "b" * 64)])
def test_a_test_named_by_its_question_or_number_resolves_to_its_case(named, expected):
    resolved = ops.resolve_case_evidence(_test_op(named), CASES)
    assert resolved.ops[0].evidence.text == f"case:{expected} {named}"
    assert not ops.history_findings(resolved), "a resolved case passes the history rule"


@pytest.mark.parametrize("named", ["3 cases failed", "case 9", "the refund answer was wrong"])
def test_a_test_that_matches_no_case_stays_as_written(named):
    assert ops.resolve_case_evidence(_test_op(named), CASES).ops[0].evidence.text == named


def test_a_test_naming_no_case_is_refused_at_p12_and_lands_at_p13():
    request = _test_op("the refund answer was wrong")
    assert [item["where"] for item in ops.history_findings(request)] == ["evidence.text"]
    assert ops.history_findings(request, case_required=False) == []
