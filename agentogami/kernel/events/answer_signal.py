"""The answer signal, one hidden line at the end of a served agent's answer.

An agent whose spec asks for it (`AgentSpec.answer_signals`) is told by the platform (`kernel/context/layers.py`,
`ANSWER_SIGNAL_INSTRUCTIONS`) to end each answer with one line in this exact form::

    [[answer-signal confidence=<low|medium|high> resolved=<yes|no|handed_off> sentiment=<negative|neutral|positive>]]

An agent whose spec has conversation tags may add `topic=<tag id>`: the one tag of the client's closed list that fits
what the person asked in this reply. The grammar takes any well-formed id (`TAG_ID`); `within_tags` then keeps it only when
the agent's own list has it, so a tag the model invented is no tag (it could never be counted), and the other three values stay.

It costs no model request: it is part of the answer the model writes anyway. Only the platform reads it.

- **It is the model's own claim** (invariant 2). Runtime stores it with the answer, in the `run.completed` payload, and
  readers show it as "the agent's own estimate". It never sets a gate, closes a case, scores quality or goes back to the
  model as a fact.
- **It never reaches a person.** The syntax is reserved for every agent: `split_signal` takes it out of every saved
  answer (runtime's end of a run, so every door that reads the saved answer reads it clean), and the delta channel
  (`deltas.py`) holds back the tail of a stream that could be the start of a marker (`signal_hold_start`) and takes out
  each marker once it is decided, before any viewer gets a byte.
- **Only one well-formed final line is a signal.** A marker in the middle of an answer, two markers, a missing or
  unknown field, a value outside the closed set, a marker that does not close: all of that is ordinary text with the
  marker syntax taken out (`strip_signal_syntax`), and no signal. The visitor's own words are never read here: only
  the model's output is.

Pure, standard library plus pydantic: events sits below runtime, compose and context, which all use it. No reference
has this line; the
stream's hold follows our own `AnswerFilter` precaution for a `<think` tag split over two pieces
(hosts/delivery_widget.py, after hermes-agent@0a374d16 gateway/stream_consumer_think.py).
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["CONFIDENCE", "MARKER_OPEN", "MAX_MARKER_BODY", "RESOLVED", "SENTIMENT", "TAG_ID", "AnswerSignal", "signal_hold_start",
           "split_signal", "strip_signal_syntax", "within_tags"]

MARKER_OPEN = "[[answer-signal"
CONFIDENCE = ("low", "medium", "high")
RESOLVED = ("yes", "no", "handed_off")
SENTIMENT = ("negative", "neutral", "positive")
# NET-NEW (docs/REFERENCE-PARAMETERS.md): the most characters between the marker's opening and its close. The longest
# well-formed body is 64 characters; past this an opening that never closed is no marker, and a stream lets it go.
MAX_MARKER_BODY = 160

# The marker's syntax wherever it is: the opening, then its body up to the close, the end of the line or the end of the
# text; or, when the body is longer than any marker, the opening alone.
_SYNTAX = re.compile(r"\[\[answer-signal\b(?:[^\]\n]{0,%d}(?:\]\]?|(?=\n)|\Z))?" % MAX_MARKER_BODY, re.IGNORECASE)
# The same syntax where the text may go on (a stream's text so far): the end of the text decides nothing, so a body is
# taken out only once `]` or a line break closes it; otherwise the opening alone, as the whole answer would do.
_SYNTAX_SO_FAR = re.compile(r"\[\[answer-signal\b(?:[^\]\n]{0,%d}(?:\]\]?|(?=\n)))?" % MAX_MARKER_BODY, re.IGNORECASE)
_FIELD = re.compile(r"([a-z_]+)=([a-z0-9_]+)")
# A conversation tag's id, as `contracts.ConversationTag.id` holds it: a letter, then letters, digits or `_`, at most 32
TAG_ID = re.compile(r"[a-z][a-z0-9_]{0,31}")
_REQUIRED = {"confidence", "resolved", "sentiment"}


class AnswerSignal(BaseModel):
    """The three values of a well-formed line, as runtime stores them. The agent's own estimate, never a measurement."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    confidence: Literal["low", "medium", "high"]
    resolved: Literal["yes", "no", "handed_off"]
    sentiment: Literal["negative", "neutral", "positive"]
    # The tag the agent picked for this reply from its client's closed list; left out of the dump when there is none,
    # so a signal without one keeps the bytes it always had
    topic: str | None = Field(default=None, exclude_if=lambda value: value is None)


def _parsed(marker: str) -> AnswerSignal | None:
    """The signal of one complete marker, or None when it is not exactly the three fields with allowed values (and, at
    most one `topic` that is a well-formed tag id)."""
    lowered = marker.lower()
    if not lowered.endswith("]]"):
        return None
    body = lowered[len(MARKER_OPEN):-2].split()
    fields: dict[str, str] = {}
    for token in body:
        found = _FIELD.fullmatch(token)
        if found is None or found[1] in fields:
            return None
        fields[found[1]] = found[2]
    if (set(fields) not in (_REQUIRED, _REQUIRED | {"topic"}) or fields["confidence"] not in CONFIDENCE
            or fields["resolved"] not in RESOLVED or fields["sentiment"] not in SENTIMENT
            or ("topic" in fields and TAG_ID.fullmatch(fields["topic"]) is None)):
        return None
    return AnswerSignal(**fields)


def within_tags(signal: AnswerSignal | None, tags: tuple[str, ...]) -> AnswerSignal | None:
    """`signal` with its topic kept only when it is one of the agent's own tag ids (`tags`, the client's closed list);
    otherwise the same signal without a topic. The client's list is the only source of a tag: never the model's word."""
    if signal is None or signal.topic is None or signal.topic in tags:
        return signal
    return signal.model_copy(update={"topic": None})


def strip_signal_syntax(text: str, *, final: bool = True) -> str:
    """`text` with every piece of marker syntax taken out, until none is left; text without any is returned as it is. For a `final` text (a
    whole answer) the whitespace a marker leaves at the end goes too; a stream's text so far keeps it (more may follow)."""
    syntax, stripped = (_SYNTAX if final else _SYNTAX_SO_FAR), text
    # until none is left: taking one out can splice a new one together ("[[" + a marker + "answer-signal"), as for the secret
    # tags (deltas._strip_tags); each pass takes out at least the 15 characters of an opening, so it ends
    while (again := syntax.sub("", stripped)) != stripped:
        stripped = again
    if stripped == text:
        return text
    return stripped.rstrip() if final else stripped


def split_signal(text: str) -> tuple[str, AnswerSignal | None]:
    """(the answer a person may read, the signal or None). The signal is the one marker of the text when it is well-formed,
    alone on the last non-empty line, and follows some answer; otherwise the marker syntax is taken out and there is none."""
    markers = list(_SYNTAX.finditer(text))
    if not markers:
        return text, None
    if len(markers) == 1:
        marker = markers[0]
        answer, after = text[:marker.start()], text[marker.end():]
        signal = _parsed(marker.group())
        if signal is not None and not after.strip() and answer.endswith("\n") and answer.strip():
            return answer.rstrip(), signal
    return strip_signal_syntax(text), None


def signal_hold_start(text: str) -> int | None:
    """Where an undecided marker could start in the text a stream has so far, or None: a tail that is the start of the
    opening (`[`, `[[ans`), or an opening whose body has not closed or ended its line yet and is no longer than any marker.
    A stream releases nothing from there on until more text, or the end of the part, decides it."""
    window = len(MARKER_OPEN) + MAX_MARKER_BODY + 2
    start = max(0, len(text) - window)
    lowered = text.lower()
    at = lowered.find("[", start)
    while at != -1:
        tail = lowered[at:]
        if MARKER_OPEN.startswith(tail):
            return at
        if tail.startswith(MARKER_OPEN):
            body = tail[len(MARKER_OPEN):]
            # open, or closed by one `]` so far, which the next piece may make the `]]` close
            closing = body.count("]") == 0 or (body.count("]") == 1 and body.endswith("]"))
            if closing and "\n" not in body and len(body) <= MAX_MARKER_BODY:
                return at
        at = lowered.find("[", at + 1)
    return None
