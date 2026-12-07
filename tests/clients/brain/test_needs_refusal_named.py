"""N3 (live run int155d-uc22-sonnet, turn 2): record_needs refused three over-long needs with one bare sentence ("too many
statements or one longer than 240 characters: keep each need to one short line"), so the model could not see which need, how long
or by how much; the three refusals of one response were the same text, and the guard's repeat counter called the siblings "the
same refusal was repeated". The refusal now names each over-long statement by its number, its first words and its length, says
the limit, and how to fix it in one call. The journey through the real kernel: tests/hosts/test_record_needs_refusal_journey.py.
"""
from __future__ import annotations

import pytest

from brain import records

# -- N3 -------------------------------------------------------------------------------------------------------------------------

# The run's own statements (tmp-uc22-int9b44 turn 2, call 26247): 248, 300 and 242 characters
LONG_248 = ("Work out who is eligible with the 7 ordered exclusion rules (no valid email, unsubscribed, bounced, do-not-contact, "
            "customer, outside UK/Ireland, emailed in last 14 days); put each eligible lead in exactly one segment: Attended, "
            "No-show, Re-engage.")
LONG_300 = ("Draft batches of at most 40 first emails (Attended, then No-show, then Re-engage, each by lead id), each personal, "
            "keeping the unsubscribe line, never inventing facts, discounts or offers; drafts only, Dee approves, the team sends "
            "from their mail tool; send window Tue-Thu 09:00-11:00 recipient time.")
SHORT = "Sort each reply: interested, objection, unsubscribe or auto-reply."
PURPOSE = "- [S1] Help the Hollin & Reeve marketing team follow up after webinars; Dee approves every batch."


def _refusal(state, args):
    with pytest.raises(records.RecordRefused) as refused:
        records._transition(state, "record_needs", args)
    return str(refused.value)


def test_three_statements_two_too_long_the_refusal_names_both_with_their_lengths_and_the_limit():
    assert (len(LONG_248), len(LONG_300)) == (248, 300)
    state = records.BrainState(needs=PURPOSE)
    text = _refusal(state, {"statements": "\n".join([LONG_248, SHORT, LONG_300]), "kind": "behavior"})
    assert 'statement 1 of 3 ("Work out who is eligible with' in text and "248 characters" in text, text
    assert 'statement 3 of 3 ("Draft batches of at most 40' in text and "300 characters" in text, text
    assert "statement 2" not in text, "a statement within the limit is not named"
    assert "240 characters" in text and "Nothing was written" in text
    assert "split" in text and "one per line" in text, "what is accepted: shorter, or the same content as more statements"
    assert "send the other statements of this call again too" in text, "the whole call was refused, the short one too"
    # after the brain shortens them (the run's own next call, 26248), the call lands
    shorter = "\n".join(["Decide who is eligible by the 7 ordered exclusions: no valid email, unsubscribed, bounced, do-not-contact, "
                         "customer, outside UK/Ireland, emailed in last 14 days.",
                         "Put each eligible lead in exactly one segment: Attended, No-show or Re-engage.", SHORT,
                         "Batches of at most 40 emails, Attended first; send window Tue-Thu 09:00-11:00 recipient time."])
    changed, ack = records._transition(state, "record_needs", {"statements": shorter, "kind": "behavior"})
    assert ack["refs"] == ["S2", "S3", "S4", "S5"] and changed.needs.count("\n- [S") == 4


def test_each_refusal_of_one_response_names_its_own_statement_so_siblings_are_not_one_repeated_refusal():
    """The run's response 26247 held three parallel calls, each with one over-long need: the three refusals were one text, and the
    guard's counter appended "the same refusal was repeated" to the second and third. Each now names its own statement."""
    state = records.BrainState(needs=PURPOSE)
    texts = [_refusal(state, {"statements": statement}) for statement in (LONG_248, LONG_300)]
    assert len(set(texts)) == 2 and 'statement 1 of 1 ("Work out who' in texts[0] and "300 characters" in texts[1]


def test_a_replace_with_an_over_long_text_is_named_and_says_replace_takes_one_statement():
    state = records.BrainState(needs=PURPOSE + "\n- [S2] Sort replies.")
    text = _refusal(state, {"action": "replace", "id": "S2", "statements": LONG_300})
    assert 'statement 1 of 1 ("Draft batches' in text and "300 characters" in text and "240 characters" in text
    assert "replace takes one statement" in text and "action add" in text, text


def test_the_refusal_stays_bounded_however_many_statements_are_over():
    # as many over-long statements as one call's text holds (the call's own cap, BRAIN_NEEDS_MAX_CHARS, comes first)
    count = 30
    many = "\n".join(f"Need number {n:03} " + "with a very long and winding description " * 6 for n in range(count))
    assert len(many) <= records.MAX_NEEDS_CHARS and all(len(line) > 240 for line in many.splitlines())
    text = _refusal(records.BrainState(needs=PURPOSE), {"statements": many})
    assert len(text) <= records.LONG_REFUSAL_MAX_CHARS, len(text)
    assert text.count("characters;") + text.count("characters.") <= records.LONG_SHOWN + 1
    assert f"statement 30 of 30" not in text and f"and {count - records.LONG_SHOWN} more" in text
    # the first words are cut, never the whole statement
    assert "with a very long and winding description with a very long" not in text


def test_the_statement_limit_is_unchanged_and_documented():
    assert records.FIELD_CAPS["statement"] == 240
    from pathlib import Path
    doc = (Path(__file__).resolve().parents[3] / "docs" / "REFERENCE-PARAMETERS.md").read_text(encoding="utf-8")
    row = next(line for line in doc.splitlines() if "LONG_SHOWN" in line)
    assert "**NET-NEW**" in row and "240" in row and "LONG_REFUSAL_MAX_CHARS" in row
