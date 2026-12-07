"""The text of a carried part (a failed turn's words in the next turn's first request; `runtime/failed_turns.py`) and
how to recognise one. Pure, below runtime and context, so the reply-language line (`context`) and the hosts' transcripts share it."""
from __future__ import annotations

from pydantic_ai.messages import ModelMessage, ModelRequest, UserPromptPart

__all__ = ["CARRIED_OPENING", "CUT_NOTE", "WORDS_START", "carried_text", "carried_words", "is_carried"]

CARRIED_OPENING = "[platform note: an earlier message of this conversation was not answered"
"""How every carried part begins (`is_carried` reads it, with the part's place)."""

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


def carried_words(text: str) -> tuple[str, bool] | None:
    """The person's words in a carried part's text and whether they were cut, or None when `text` is not one."""
    if not text.startswith(CARRIED_OPENING) or WORDS_START not in text:
        return None
    line, words = text.split(WORDS_START, 1)
    return words, CUT_NOTE in line


def is_carried(message: ModelMessage, index: int) -> bool:
    """Whether part `index` of `message` is a carried part: a user part that begins with `CARRIED_OPENING` and is followed by
    another user part of the same request. A person's message is one user part, the last of its request, so text alone never
    hides a person's words."""
    if not isinstance(message, ModelRequest):
        return False
    part = message.parts[index]
    return (isinstance(part, UserPromptPart) and isinstance(part.content, str) and part.content.startswith(CARRIED_OPENING)
            and any(isinstance(later, UserPromptPart) for later in message.parts[index + 1:]))
