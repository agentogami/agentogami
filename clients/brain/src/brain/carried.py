"""The client's words inside a carried part (the platform's copy of a failed turn's message in the next turn's first
request, written by the kernel's `agentogami/kernel/events/carried.py`). The brain imports only `agentogami.api`, so it reads the
fixed format here; tests/clients/brain/test_carried_words.py pins it to the kernel's."""
from __future__ import annotations

OPENING = "[platform note: an earlier message of this conversation was not answered"
STOPPED_OPENING = "[platform note: an earlier turn was stopped before it finished."
WORDS_START = " The message:]\n"
CUT_NOTE = "The message is cut to its start."


def carried_words(message, index):
    """(the client's words, whether they were cut) when part `index` of `message` is a carried part: a user part that begins
    with the fixed opening and is followed by another user part of its request (a client's message is one part, the last);
    else None. The platform's notice of what a stopped turn already did is a carried part with no words: ("", False)."""
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    if not isinstance(message, ModelRequest):
        return None
    part = message.parts[index]
    if not (isinstance(part, UserPromptPart) and isinstance(part.content, str)
            and any(isinstance(later, UserPromptPart) for later in message.parts[index + 1:])):
        return None
    if part.content.startswith(STOPPED_OPENING):
        return "", False
    if not (part.content.startswith(OPENING) and WORDS_START in part.content):
        return None
    line, words = part.content.split(WORDS_START, 1)
    return words, CUT_NOTE in line
