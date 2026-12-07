"""The answer signal line, its grammar and the stream's hold (kernel/events/answer_signal.py).

A served agent ends an answer with one line only the platform reads. These tests pin the rules that make it safe: a
well-formed final line becomes a signal and leaves the answer; anything else is ordinary text with the marker syntax
taken out and no signal; and a stream never lets a marker, or the start of one, out before it is decided."""

from __future__ import annotations

import pytest

from agentogami.kernel.events.answer_signal import AnswerSignal, signal_hold_start, split_signal, strip_signal_syntax

LINE = "[[answer-signal confidence=low resolved=no sentiment=negative]]"


def test_a_well_formed_final_line_is_the_signal_and_leaves_the_answer() -> None:
    answer, signal = split_signal("We open at nine.\n" + LINE + "\n")
    assert answer == "We open at nine."
    assert signal == AnswerSignal(confidence="low", resolved="no", sentiment="negative")


def test_the_three_fields_may_come_in_any_order_and_any_case() -> None:
    _, signal = split_signal("Done.\n[[Answer-Signal sentiment=Positive resolved=handed_off confidence=HIGH]]")
    assert signal == AnswerSignal(confidence="high", resolved="handed_off", sentiment="positive")


@pytest.mark.parametrize("text, shown", [
    # in the middle of an answer: the line is not final
    ("First part.\n" + LINE + "\nSecond part.", "First part.\n\nSecond part."),
    # twice: neither counts
    ("Answer.\n" + LINE + "\n" + LINE, "Answer."),
    # a field missing, a value outside the closed set, a field twice, an unknown field
    ("Answer.\n[[answer-signal confidence=low resolved=no]]", "Answer."),
    ("Answer.\n[[answer-signal confidence=sure resolved=no sentiment=neutral]]", "Answer."),
    ("Answer.\n[[answer-signal confidence=low confidence=high resolved=no sentiment=neutral]]", "Answer."),
    ("Answer.\n[[answer-signal confidence=low resolved=no sentiment=neutral mood=ok]]", "Answer."),
    # not on a line of its own
    ("Answer. " + LINE, "Answer."),
    # never closed
    ("Answer.\n[[answer-signal confidence=low resolved=no", "Answer."),
    # only the line, no answer before it
    (LINE, ""),
])
def test_anything_but_one_well_formed_final_line_is_text_without_the_marker_and_no_signal(text: str, shown: str) -> None:
    answer, signal = split_signal(text)
    assert signal is None
    assert answer == shown
    assert "answer-signal" not in answer.lower() and "[[" not in answer


def test_text_without_the_marker_is_returned_unchanged() -> None:
    text = "A list: [1] and [[a wiki link]] stay.\n"
    assert split_signal(text) == (text, None)
    assert strip_signal_syntax(text) == text


@pytest.mark.parametrize("tail, held_from", [
    ("Hello [", 6), ("Hello [[", 6), ("Hello [[answ", 6), ("Hello [[ANSWER-SIG", 6),
    ("Hello [[answer-signal confidence=lo", 6),
    ("Hello [[a wiki", None), ("Hello [x", None), ("Hello", None),
    ("Hello [[answer-signal confidence=low]] done", None),   # closed: no longer undecided
])
def test_the_stream_holds_from_where_an_undecided_marker_could_start(tail: str, held_from: int | None) -> None:
    assert signal_hold_start(tail) == held_from


def test_an_opened_marker_that_never_closes_is_released_once_it_is_longer_than_any_marker() -> None:
    text = "Hi [[answer-signal " + "x" * 400
    assert signal_hold_start(text) is None


# ---- the conversation tag (`topic=`), picked from the agent's closed list -----------------------------------------

TOPIC_LINE = "[[answer-signal confidence=high resolved=yes sentiment=neutral topic=billing]]"


def test_a_topic_is_read_beside_the_three_fields_and_a_signal_without_one_keeps_its_old_bytes() -> None:
    from agentogami.kernel.events.answer_signal import within_tags
    answer, signal = split_signal("Your invoice is paid.\n" + TOPIC_LINE)
    assert answer == "Your invoice is paid."
    assert signal == AnswerSignal(confidence="high", resolved="yes", sentiment="neutral", topic="billing")
    assert within_tags(signal, ("billing", "delivery")) == signal
    plain = AnswerSignal(confidence="low", resolved="no", sentiment="negative")
    assert plain.model_dump(mode="json") == {"confidence": "low", "resolved": "no", "sentiment": "negative"}


def test_a_topic_outside_the_agents_tag_list_is_no_tag_and_the_rest_of_the_line_stays() -> None:
    """The attack: the model (or a visitor who talked it into it) names a tag the client never wrote. It cannot be counted, so
    it is dropped; the agent's other three values are still its estimate."""
    from agentogami.kernel.events.answer_signal import within_tags
    _, invented = split_signal("Sure.\n[[answer-signal confidence=high resolved=yes sentiment=positive topic=refund_fraud]]")
    assert invented is not None and invented.topic == "refund_fraud"
    assert within_tags(invented, ("billing", "delivery")) == AnswerSignal(confidence="high", resolved="yes", sentiment="positive")
    assert within_tags(invented, ()).topic is None, "an agent without tags keeps none"
    assert within_tags(None, ("billing",)) is None


@pytest.mark.parametrize("value", ["9lives", "Billing_Desk_" + "x" * 40, "a-b", "billing,delivery"])
def test_a_topic_that_is_no_tag_id_makes_the_line_malformed(value: str) -> None:
    answer, signal = split_signal(f"Answer.\n[[answer-signal confidence=low resolved=no sentiment=neutral topic={value}]]")
    assert signal is None and answer == "Answer."


def test_a_topic_named_twice_is_malformed() -> None:
    _, signal = split_signal("Answer.\n[[answer-signal confidence=low resolved=no sentiment=neutral topic=a topic=b]]")
    assert signal is None


def test_the_instructions_name_the_clients_tags_only_when_there_are_some() -> None:
    """No tags, the platform's block is the same bytes as before (every agent built without tags keeps its prompt);
    with tags, the line asks for `topic=` and the list follows as a fact, one general sentence, each `id: label — meaning`."""
    from agentogami.contracts import ConversationTag
    from agentogami.kernel.context.layers import ANSWER_SIGNAL_INSTRUCTIONS, answer_signal_instructions
    assert answer_signal_instructions(()) is ANSWER_SIGNAL_INSTRUCTIONS
    text = answer_signal_instructions((ConversationTag(id="billing", label="Billing", meaning="An invoice or a payment"),
                                       ConversationTag(id="tag_2", label="ارسال")))
    assert text.startswith(ANSWER_SIGNAL_INSTRUCTIONS.split("\n", 1)[0])
    assert "sentiment=<negative|neutral|positive> topic=<tag id>]]" in text
    assert "Pick at most one per reply, only from this list, or none:\n- billing: Billing — An invoice or a payment\n- tag_2: ارسال\n" in text
