"""The delta channel never lets an answer signal marker out, also when it is split across stream pieces.

Redaction runs once at publish, before the fan-out (deltas.py), so this is the one stream path every door reads (the chat
page, the widget, `/v1` and the host's own event stream). A text part's tail that could be the start of a marker is held
until it is decided; a decided marker is taken out; what is not a marker is released unchanged. A tool call's arguments are
data, not an answer, and are not touched."""

from __future__ import annotations

import pytest
from test_deltas import RUN, streamed, watched

from agentogami.kernel.events.deltas import Delta, DeltaChannel

ANSWER = "Our shop opens at nine and closes at six on weekdays; on Saturday it closes at two."
LINE = "[[answer-signal confidence=medium resolved=yes sentiment=positive]]"


def pieces(text: str, size: int) -> list[str]:
    return [text[at:at + size] for at in range(0, len(text), size)]


@pytest.mark.parametrize("size", [1, 2, 3, 5, 7, 8, 13, 40, 200])
def test_a_final_marker_split_across_pieces_never_leaves_and_the_answer_arrives_whole(size: int) -> None:
    items = streamed(pieces(ANSWER + "\n" + LINE, size))
    texts = [item.text for item in items]
    assert not any("[" in text for text in texts), texts
    assert "".join(texts).rstrip() == ANSWER


@pytest.mark.parametrize("size", [1, 4, 9, 64])
def test_a_marker_in_the_middle_is_taken_out_and_the_text_around_it_still_flows(size: int) -> None:
    items = streamed(pieces("First part.\n" + LINE + "\nSecond part.", size))
    joined = "".join(item.text for item in items)
    assert "[" not in joined and "answer-signal" not in joined
    assert joined == "First part.\n\nSecond part."


@pytest.mark.parametrize("size", [1, 3, 100])
def test_brackets_that_are_no_marker_are_released_unchanged(size: int) -> None:
    text = "See [1] and [[the wiki]] and [ok]. " * 4
    items = streamed(pieces(text, size))
    assert "".join(item.text for item in items) == text


def test_a_tool_calls_arguments_are_not_touched() -> None:
    args = '{"note": "' + LINE + '"}'

    def produce(channel: DeltaChannel) -> None:
        for piece in pieces(args, 5):
            channel.publish(RUN, Delta("tool_args", 0, piece, "call-1", "note.write"))
        channel.end(RUN)

    items = watched(produce)
    assert "".join(item.text for item in items) == args


# The review's fuzz (review of finding 4), seeded: fragments that make markers, half markers, overlong and spliced
# ones, brackets that are none, other scripts. Over random chunkings the stream must show exactly the answer that is stored.
_FRAGMENTS = ["[", "]", "[[", "]]", "\n", " ", "a", "answer-signal", "[[answer-signal", "[[answer-signal ", "confidence=high",
              " resolved=yes", " sentiment=positive", "]]", "x" * 40, "x" * 150, "[[ans", "سلام", "👩‍👧", "[[1, 2]]", "\n\n", "  "]


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_over_random_texts_and_chunkings_the_stream_shows_exactly_the_stored_answer(seed: int) -> None:
    import random

    from agentogami.kernel.events.answer_signal import split_signal
    from agentogami.kernel.events.deltas import _AnswerRedactor
    rnd = random.Random(seed)
    diverged = []
    for _ in range(20_000):
        text = "".join(rnd.choice(_FRAGMENTS) for _ in range(rnd.randint(1, 30)))
        redactor, shown, at = _AnswerRedactor(), [], 0
        while at < len(text):
            size = rnd.randint(1, rnd.choice([1, 3, 8, 64, 500]))
            shown.append(redactor.feed(text[at:at + size]))
            at += size
        shown.append(redactor.flush())
        stored = split_signal(text)[0]
        if "".join(shown) != stored:
            diverged.append((text, "".join(shown), stored))
        if "[[answer-signal" not in text.lower():
            assert stored == text, "text without the reserved literal is never changed"
    assert diverged[:3] == [] and len(diverged) == 0
