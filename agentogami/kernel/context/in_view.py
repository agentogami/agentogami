"""What the pinned-documents port hands the request tail: the block it places in front of the agent, and which documents it holds.

The host's retrieval port answers it (`hosts/knowledge_wiring.LocalRetrieval.pinned`, rendered by `capabilities/retrieval/pinned`), the
tail places the text (`context/tail.py`, step 5) and dispatch's citation writer records the names (`FencedCitations.write_in_view`),
so the documents an answer lists as in view are the ones that were placed, never what the model says it read."""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["InView"]


@dataclass(frozen=True)
class InView:
    text: str
    documents: tuple[tuple[str, str], ...]
    """`(source id, name)` of each document whose text is whole in `text`, in its order."""
