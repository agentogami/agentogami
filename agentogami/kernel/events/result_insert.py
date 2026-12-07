"""A tool's finished text can be the reply without the model typing it again (the reply marker).

A designer may mark a tool whose text result is a finished reply (`ToolSpec.reply`; a designed tool's `-> Reply`,
`agentogami/custom_tools.py`). Its description tells the model that, to give that text to the person as it is, it writes
`[[result:<tool name>]]` in its reply where the text belongs. At the run's end the platform puts the tool's stored text
there (`final_answer`, called by runtime's run-end writer), so a weekly report or a batch of drafts is not typed out a
second time as output tokens. The model keeps the choice on every reply: it may place the result, write around it, or
write its own text. Nothing is ever appended for it.

- **Only this run's own text results, one per marker.** A tool's markers take its calls in the run's own stored messages in
  call order: N markers after N calls get the N texts in order; fewer markers take the last calls (one marker after
  several calls is the last call, so a corrected call supersedes the first); a marker past the calls is removed and
  recorded, so a text is never shown twice. A call answers with its text when its result is a mapping whose `result` is a
  string and that has no `error` (the shape a designed tool answers with, `hosts/custom_tools.py`; every failure of it is
  a mapping with `error`); a failed call the model called the tool again after is left out, a failed last call takes its
  marker's place and places nothing (an older text never stands in for it). Never an earlier
  run's result in the same session, a child run's (its messages are its own run's), a retry prompt, a failed call, a
  tool that is not marked, or a result the dispatch spilled to an artifact or cut (its stored content is the
  `<persisted-output>` block or the truncation, not the text: such a marker is not placed, `result_too_large`). The
  pattern is Hermes's guard for the media tags it adds to a reply (hermes-agent gateway/run_turn_runner.py
  `_append_auto_media_tags`: only this turn's tool results, sliced at the history's length), with changes: nothing is
  appended, the model places the result itself, and a marker that cannot be placed is removed and recorded.
- **One pass.** Markers are found in the model's own text once; a marker inside an inserted text stays as the tool wrote
  it. The person's own message is never read here.
- **The answer signal is the model's alone.** Runtime splits the model's signal line off first (`split_signal`), then
  places the results, and the answer signal syntax inside an inserted text is taken out (`strip_signal_syntax`), so a
  tool's text can never act as the agent's signal. Redaction runs after, on the whole answer (`lifecycle._end_once`).
- **Recorded.** What was placed (`Placed`: the call, the tool, the inserted text's sha256 and length) and what was not
  (`Unplaced`: the tool and why) ride the `run.completed` payload. The stored messages keep the marker, the true record
  of what the model wrote; the run row holds the answer with the text in place.
- **No viewer receives the marker.** The live stream holds back a tail that could open one and, once a part holds a
  complete opening, releases nothing more of it (`deltas._AnswerRedactor`): the saved answer completes the stream. A
  later turn whose earlier tool result was shortened reads the placed text instead of a marker (`keep_placed`, in the
  pair validator after `shortening.shorten_tool_results`).

An agent whose tools mark none is unchanged: its text is not read for markers anywhere (`final_answer`, the output
check, the history copy). Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolReturnPart

from agentogami.kernel.events.answer_signal import AnswerSignal, split_signal, strip_signal_syntax

__all__ = ["RESULT_OPEN", "Placed", "Unplaced", "final_answer", "has_marker", "keep_placed", "place", "result_hold_start",
           "retry_words", "strip_markers"]

RESULT_OPEN = "[[result:"
# The marker: the opening, a tool name (a ToolSpec `_Name`'s characters, at most 64), the close. "result" in any case, and
# spaces around the name, as a model may write it; the name itself is matched exactly.
_MARKER = re.compile(r"\[\[result:\s*([A-Za-z0-9_.\-]{1,64})\s*\]\]", re.IGNORECASE)
# dispatch/spill.py's two stand-ins for a result too large for the model: the persisted block and the inline truncation
_PERSISTED = "<persisted-output>"
_TRUNCATED = re.compile(r"\[Truncated: tool response was [\d,]+ chars\. Full output could not be saved\.\]\s*$")

Reason = Literal["not_reply_tool", "no_text_result", "result_too_large"]


class Placed(BaseModel):
    """One marker the platform replaced: the call whose result was placed, its tool, and the inserted text's sha256 and
    length in characters."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    call_id: str
    tool: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    chars: int = Field(ge=0)


class Unplaced(BaseModel):
    """One marker the platform removed, and why: the tool is not marked for it, no call of it in this run answered with its
    text, or its text was too large and was stored as an artifact (it is not placed in this version)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    tool: str
    reason: Reason


def has_marker(text: str) -> bool:
    return isinstance(text, str) and _MARKER.search(text) is not None


def strip_markers(text: str) -> str:
    """`text` with every reply marker taken out: the partial answer of a run that did not complete, which places none."""
    return _MARKER.sub("", text) if isinstance(text, str) else text


def _text_of(content) -> str | None:
    """A reply tool's text result: a mapping whose `result` is a string and that has no `error`; else None."""
    if isinstance(content, Mapping) and "error" not in content and isinstance(content.get("result"), str):
        return content["result"]
    return None


def _too_large(content) -> bool:
    return isinstance(content, str) and (content.startswith(_PERSISTED) or _TRUNCATED.search(content) is not None)


# One call of a reply tool as a marker may use it: its text (call id, text), a failure, or a text too large to place.
_Slot = tuple[str, str] | Literal["failed", "result_too_large"]


def _results(messages: Sequence[ModelMessage], reply_tools: Collection[str]) -> dict[str, list[_Slot]]:
    """{tool: its calls' outcomes in `messages`, in call order}. a failed call the model called the tool again after is
    left out (the later call answers in its place); a failed last call stays, so an older text never stands in for it."""
    found: dict[str, list[_Slot]] = {}
    for message in messages:
        if not isinstance(message, ModelRequest):
            continue
        for part in message.parts:
            if not isinstance(part, ToolReturnPart) or part.tool_name not in reply_tools:
                continue
            slots = found.setdefault(part.tool_name, [])
            if slots and slots[-1] == "failed":
                slots.pop()
            text = _text_of(part.content) if part.outcome == "success" else None
            slots.append((part.tool_call_id, text) if text is not None
                         else "result_too_large" if _too_large(part.content) else "failed")
    return found


def _assign(texts: Sequence[str], results: Mapping[str, list[_Slot]]) -> dict[str, list[_Slot | None]]:
    """{tool: the slot of each of its markers in `texts`, in order}. Within one run the markers of a tool take its calls
    in call order: N markers after N calls get the N results; fewer markers take the last calls (one marker after several
    calls is the last, a corrected call supersedes the first); a marker past the calls gets None, so no text is shown twice."""
    counts: dict[str, int] = {}
    for text in texts:
        for match in _MARKER.finditer(text):
            counts[match[1]] = counts.get(match[1], 0) + 1
    out: dict[str, list[_Slot | None]] = {}
    for tool, count in counts.items():
        slots = results.get(tool, [])
        out[tool] = list(slots[-count:]) if count <= len(slots) else [*slots, *([None] * (count - len(slots)))]
    return out


def place(text: str, messages: Sequence[ModelMessage], reply_tools: Collection[str]
          ) -> tuple[str, tuple[Placed, ...], tuple[Unplaced, ...]]:
    """`text` with each marker replaced, in one pass, by the text of its own call of its tool in `messages` (the run's own;
    `_assign` matches markers to calls in call order), with the answer signal syntax taken out of the inserted text; a marker that cannot be placed is removed. Returns
    (the text, what was placed, what was removed)."""
    if not has_marker(text):
        return text, (), ()
    slots = _assign((text,), _results(messages, reply_tools))
    placed: list[Placed] = []
    unplaced: list[Unplaced] = []

    def one(match: re.Match[str]) -> str:
        tool = match[1]
        if tool not in reply_tools:
            unplaced.append(Unplaced(tool=tool, reason="not_reply_tool"))
            return ""
        slot = slots[tool].pop(0)
        if not isinstance(slot, tuple):
            unplaced.append(Unplaced(tool=tool, reason="result_too_large" if slot == "result_too_large" else "no_text_result"))
            return ""
        call_id, result = slot
        piece = strip_signal_syntax(result, final=False)
        placed.append(Placed(call_id=call_id, tool=tool, sha256=hashlib.sha256(piece.encode("utf-8")).hexdigest(),
                             chars=len(piece)))
        return piece

    return _MARKER.sub(one, text), tuple(placed), tuple(unplaced)


def final_answer(output: str, messages: Sequence[ModelMessage], reply_tools: Collection[str]
                 ) -> tuple[str, AnswerSignal | None, tuple[Placed, ...], tuple[Unplaced, ...]]:
    """The answer a person reads from the model's `output`: its signal line split off first (so an inserted text never acts
    as the signal), then the results placed. An agent with no reply tool gets `split_signal`'s answer unchanged."""
    answer, signal = split_signal(output)
    if not reply_tools:
        return answer, signal, (), ()
    answer, placed, unplaced = place(answer, messages, reply_tools)
    return answer, signal, placed, unplaced


_WORDS = {
    "not_reply_tool": "{tool} is not a tool whose result can be placed in a reply",
    "no_text_result": ("no call of {tool} in this reply answered with its text, or it has more markers than such calls "
                       "(after several calls, one marker per call, in call order)"),
    "result_too_large": "the result of {tool} is too large to be placed",
}


def retry_words(unplaced: Sequence[Unplaced]) -> str:
    """The output check's retry prompt for markers that cannot be placed (`context/identity.py`)."""
    reasons = "; ".join(dict.fromkeys(_WORDS[item.reason].format(tool=item.tool) for item in unplaced))
    return (f"Your reply has a [[result:...]] marker that cannot be placed: {reasons}. Call the tool first, or write the "
            "reply in your own words without the marker.")


def result_hold_start(text: str) -> int | None:
    """Where a tail of a stream's text so far could still open a marker (`[`, `[[res`, any case), or None. A complete
    opening is the stream's to decide (`deltas._AnswerRedactor` holds the rest of the part)."""
    lowered = text[-len(RESULT_OPEN):].lower()
    for start in range(len(lowered)):
        if RESULT_OPEN.startswith(lowered[start:]):
            return len(text) - len(lowered) + start
    return None


def keep_placed(original: Sequence[ModelMessage], shortened: Sequence[ModelMessage]) -> list[ModelMessage]:
    """The request copy `shortened` (`original` with older tool results shortened, part for part) with each marker of a
    response whose tool result the shortening cut replaced by that result's text, as the person read it: a later turn
    never shows a marker whose result it can no longer see. A marker whose result is still in the copy stays (the model
    reads both); the stored messages are never changed. Results are matched within one SDK run (`run_id`), as `place`
    matches them within the run."""
    if len(original) != len(shortened) or not any(
            isinstance(message, ModelResponse) and any(isinstance(part, TextPart) and has_marker(part.content)
                                                      for part in message.parts) for message in shortened):
        return list(shortened)
    cut: dict[str | None, set[str]] = {}
    for before, after in zip(original, shortened):
        if isinstance(before, ModelRequest) and before is not after:
            for old, new in zip(before.parts, after.parts):
                if isinstance(old, ToolReturnPart) and old.content != getattr(new, "content", old.content):
                    cut.setdefault(before.run_id, set()).add(old.tool_name)
    if not cut:
        return list(shortened)
    out: list[ModelMessage] = []
    for index, message in enumerate(shortened):
        tools = cut.get(message.run_id) if isinstance(message, ModelResponse) else None
        if tools and any(isinstance(part, TextPart) and has_marker(part.content) for part in message.parts):
            own = [item for item in original[:index] if item.run_id == message.run_id]
            slots = _assign([part.content for part in message.parts if isinstance(part, TextPart)], _results(own, tools))

            def one(match: re.Match[str]) -> str:
                if match[1] not in tools:
                    return match[0]
                found = slots[match[1]].pop(0)
                return strip_signal_syntax(found[1], final=False) if isinstance(found, tuple) else match[0]

            message = replace(message, parts=[replace(part, content=_MARKER.sub(one, part.content))
                                              if isinstance(part, TextPart) else part for part in message.parts])
        out.append(message)
    return out
