"""What a brain request currently states, read as the model reads it.

Since every statement stays in the history where it was made, and a section is stated again only when it changes, so a
request holds several statements of one section; the newest is the current one. `newest(body)` maps each section's name (as
`hosts/brain_sections.py` names it) to its newest statement in a request body (the provider's JSON), and `statements(body)`
lists every layer-7 statement in order, for an assertion about all of them.
"""
from __future__ import annotations

import json

from agentogami.hosts.brain_sections import brain_sections


def _texts(body):
    request = json.loads(body) if isinstance(body, (str, bytes)) else body
    for message in request["messages"]:
        if message["role"] != "user" or not isinstance(message["content"], list):
            continue
        for part in message["content"]:
            if part.get("type") == "text" and part.get("text"):
                yield part["text"]


def statements(body):
    """Every section statement in the request, in order, as (name, text), each with the tail's fixed line when it replaces an
    earlier statement (`context/tail.REPLACES`)."""
    return [(section.name, section.text) for text in _texts(body) if text.startswith(("## ", "<", "(The ", "(This "))
            for section in brain_sections(text)]


def newest(body):
    """Each section's newest statement in the request, by name."""
    return dict(statements(body))
