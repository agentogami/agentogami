"""The text of a carried part (a failed turn's words, or the notice of what a stopped turn already did, in the next turn's
first request; `runtime/failed_turns.py`) and how to recognise one. Pure, below runtime and context, so the reply-language
line (`context`) and the hosts' transcripts share it."""
from __future__ import annotations

from pydantic_ai.messages import ModelMessage, ModelRequest, UserPromptPart

__all__ = ["CARRIED_OPENING", "CUT_NOTE", "STOPPED_OPENING", "WORDS_START", "carried_text", "carried_words", "is_carried",
           "stopped_text"]

CARRIED_OPENING = "[platform note: an earlier message of this conversation was not answered"
"""How every carried part of a failed turn begins (`is_carried` reads it, with the part's place)."""

STOPPED_OPENING = "[platform note: an earlier turn was stopped before it finished."
"""How the notice of a stopped turn's writes begins (the person stopped it, or a newer message took its place): a carried part
too, with no words of the person in it."""

WORDS_START = " The message:]\n"
"""Where the platform line ends and the person's words begin (`carried_words`)."""

CUT_NOTE = "The message is cut to its start."


def carried_text(words: str, reason: str, *, writes: bool, cut: bool = False) -> str:
    """One carried turn: the fixed platform line, then the person's words."""
    line = f"{CARRIED_OPENING}: its turn stopped ({reason}). Nothing its tools did or returned is shown here."
    if writes:
        line += " Some of its actions were already carried out: check before doing one again."
    if cut:
        line += " " + CUT_NOTE
    return line + WORDS_START + words


def stopped_text(carried_out: dict[str, int], may_have: dict[str, int]) -> str:
    """The notice of a turn the person stopped after it wrote: the tools (name and count) whose writes finished and the tools
    whose writes may have. Names only: no argument, result or word of the model or the person."""
    def listed(counts: dict[str, int]) -> str:
        return ", ".join(f"{tool} ({counts[tool]})" for tool in sorted(counts))
    line = STOPPED_OPENING
    if carried_out:
        line += f" Before it stopped, these actions were already carried out: {listed(carried_out)}."
    if may_have:
        line += (" These may have been carried out: " if carried_out
                 else " Before it stopped, these actions may have been carried out: ") + listed(may_have) + "."
    return line + " Check before doing one again.]"


def carried_words(text: str) -> tuple[str, bool] | None:
    """The person's words in a carried part's text and whether they were cut, or None when `text` is not one. The notice of a
    stopped turn is a carried part with no words."""
    if text.startswith(STOPPED_OPENING):
        return "", False
    if not text.startswith(CARRIED_OPENING) or WORDS_START not in text:
        return None
    line, words = text.split(WORDS_START, 1)
    return words, CUT_NOTE in line


def is_carried(message: ModelMessage, index: int) -> bool:
    """Whether part `index` of `message` is a carried part: a user part that begins with `CARRIED_OPENING` or
    `STOPPED_OPENING` and is followed by another user part of the same request. A person's message is one user part, the
    last of its request, so text alone never hides a person's words."""
    if not isinstance(message, ModelRequest):
        return False
    part = message.parts[index]
    return (isinstance(part, UserPromptPart) and isinstance(part.content, str)
            and part.content.startswith((CARRIED_OPENING, STOPPED_OPENING))
            and any(isinstance(later, UserPromptPart) for later in message.parts[index + 1:]))
