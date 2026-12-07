"""05.17/04.88 fixed host composition, SDK-free (design 5, 12.2).

Each field retains its destination's ownership and dispatch checks. This value
is produced only by the authenticated host, never inferred from tool arguments.
"""
from dataclasses import dataclass, replace
from typing import Awaitable, Callable

from brain.build_destination import BrainBuildDestination
from brain.note_destination import _BoundNotes
from brain.connection_destination import _BoundConnections
from brain.records import BrainState, brain_state


@dataclass(frozen=True)
class _NoteSnapshot:
    state: BrainState
    problem: str = ""
    untrusted_files: tuple[tuple[str, str], ...] = ()
    version: tuple = ()
    settled: bool = True

    def with_history(self, messages):
        previous = brain_state(messages)
        # Genuine stage-2 call/result records survive their existing session.
        # New workspace records retain the current file's stable S IDs. Older
        # decisions still contribute all conservative research obligations.
        current = self.state
        return replace(current, needs=current.needs or previous.needs,
            briefing=current.briefing if current.revision else previous.briefing,
            decisions=previous.decisions + current.decisions,
            adrs=previous.adrs + current.adrs, opened=previous.opened,
            named_cards=previous.named_cards | current.named_cards,
            issued=tuple(sorted({k: max(dict(previous.issued).get(k, 0), dict(current.issued).get(k, 0))
                                 for k in {*dict(previous.issued), *dict(current.issued)}}.items())),
            adr_left_out=current.adr_left_out if current.adrs else previous.adr_left_out,
            tied_once=tuple(sorted({**dict(previous.tied_once), **dict(current.tied_once)}.items())))


class HomeRefused(Exception):
    """BF.2: a home read the host refused with a fixed reason (a foreign and a missing agent read the same). Nothing
    was read past the refusal; the tool answers it as a known no-effect result."""


@dataclass(frozen=True)
class _BoundHome:
    """BF.2 (brain-first-studio §3.2): the host's three home reads for one authenticated person, bound per run. `workspace_id`
    is the design conversation's own agent, None in the person's Home conversation. Each read takes the principal from the
    run identity the host bound; no argument names a principal."""
    agents: Callable[[str | None], Awaitable[dict]]
    inbox: Callable[[], Awaitable[dict]]
    quality: Callable[..., Awaitable[dict]]   # (workspace_id or None, failed_from or None)
    workspace_id: str | None = None


@dataclass(frozen=True)
class _BoundProject:
    """WS-A (brain/project_files.py): the host's renders of ONE workspace's project tree for ONE authenticated person, bound per
    run (`agentogami/hosts/project_files.py:project_facet`). `listing()` is project_list's answer; `read(path)` the whole rendered
    text of one tree path (already checked by `project_files.tree_path`), or `ProjectRefused`. No argument names a workspace or
    a principal."""
    listing: Callable[[], Awaitable[dict]]
    read: Callable[[str], Awaitable[str]]
    workspace_id: str


@dataclass(frozen=True)
class _BoundBrain:
    build: BrainBuildDestination
    documents: _BoundNotes
    connections: _BoundConnections
    notes: _NoteSnapshot
    designer: object = None    # 05.37: the typed-operation draft facet (hosts/brain_designer_tools); None where absent
    home: object = None        # BF.2: the home reads (`_BoundHome`) bound to this conversation's workspace; None where absent
    project: object = None     # WS-A: the project tree (`_BoundProject`), bound only at prompt p12; None where absent
    # The host's attempts recorder for this run (agentogami/hosts/attempts.recorder), an async (tool, code, detail) the guard
    # hands each outcome to (brain/guards.py); bound only at prompt p12, None where absent
    attempts: object = None
