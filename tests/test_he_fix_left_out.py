"""HE fix plan item 7 — the refusal about a capability left out offers the cheap path
(prompt p9; card: tool_def_dispatch).

Found at HEAD (the reflection, item 7): next-round item a (p8) refuses ``propose_spec``
while the decisions or an ADR of this conversation name an optional card the design
leaves out whose research topic was not opened. Any exact id anywhere counts as naming
it ("subagents not needed" included), the named set never shrinks, and the only way out
is to open the topic, so a design that weighs every capability pays for every topic: in
the confirmation re-run the first propose_spec was refused in 8 of 10 cases, research_read
ran 110 times against 25 the run before, and the brain cost 3.6 times as much
(docs/reports/2026-10-04-bridge-confirmation-rerun.md). HE: "make the refusal offer the
cheap path (drop from the left-out list what serves no stated need, or open it)."

At p9 (the owner's D2, "use your recommendations", 2026-10-05; the reflection's plan):
``write_adr`` takes ``left_out``, one line per capability the design leaves out:
``<id>: <need ids> — why`` when it could serve a stated need, ``<id>: none — why`` when
it serves none. Only the latest ADR's list counts. A card tied to a need must have its
topic opened; a "none" card needs no reading and reaches the closing summary's "What it
won't do", so the client sees it before confirming; a card once tied to a need cannot be
ruled out unread; a named card with no line and no reading is refused, offering both
paths in one refusal. A wrong line is refused and nothing is written, naming what is
wrong (b14 tool_def_dispatch C2). p8 answers byte for byte (``test_brain_p9.py``).

Attack-asserting: each forbidden thing REFUSES and writes nothing.

(G1) REMOVED the refusals described above (a wrong left_out line, and the proposal held until a left-out card's topic
was opened): the notes are optional and nothing in them is a precondition. The tests below now assert that. The left_out
field, its prompt wording and what a proposal CITES are unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from brain.prompt import render_system_prompt
from brain.ext.research import ResearchStore, derive_snapshot_id, parse_pack_text
from brain.ext.workspace import WorkspaceStore
from tests.native_brain import Conversation, NoteSession

FIX = Path(__file__).resolve().parent / "fixtures" / "research"
B14 = FIX / "pack-b14-budgets.js"          # TEST FIXTURE: the labelled b14 budgets subset


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.fixture()
def cards_pack(tmp_path):
    """TEST FIXTURE, built here, not research: the b14 budgets subset with its budgets topic
    copied under three optional card names, so a topic exists for planning_tools,
    subagents and rag_quality (as in tests/test_brain_p8.py). Only the topic ids matter."""
    data = parse_pack_text(B14.read_text(encoding="utf-8"))
    for card in ("planning_tools", "subagents", "rag_quality"):
        data["topics"][card] = json.loads(json.dumps(data["topics"]["budgets"]))
    data["meta"]["snapshot_id"] = derive_snapshot_id(data)
    path = tmp_path / "cards-pack.js"
    path.write_text("window.KB = " + json.dumps(data, ensure_ascii=False) + ";\n",
                    encoding="utf-8")
    store = WorkspaceStore(tmp_path / "workspaces")
    rs = ResearchStore(store.root / ".platform")
    rs.copy_in(path, data["meta"]["snapshot_id"])
    return store, rs, data["meta"]["snapshot_id"]


def _brain(rs=None):
    """A conversation whose needs are S1, S2, and (with a pack) the b14 recommendation already read."""
    conv = Conversation()
    conv.record("record_needs", {"statements": "Remind me what is left after each job\n"
                                              "Answer price questions"})       # S1, S2
    return conv


def _spec(toggles=None, sid=None) -> str:
    spec = {"v": 1, "toggles": toggles or {}, "system_prompt": "Answer from the price list."}
    if sid is not None:
        spec["research"] = {"snapshot_id": sid, "recommendations": ["budgets.R1"]}
    return json.dumps(spec)


def _propose(conv, rs, sid, toggles=None) -> str:
    """The propose-time guard (`records.design_refusal`): '' lets the design through."""
    return conv.propose(_spec(toggles, sid), rs)


def _adr(conv, left_out: str | None = None, rejected="planning_tools: tasks are one step"):
    args = {"title": "Design", "ladder_path": "1 simplicity; 2 capabilities",
            "decision": "one agent", "alternatives_rejected": rejected}
    if left_out is not None:
        args["left_out"] = left_out
    return conv.record("write_adr", args)


def _reads(conv, sid) -> None:
    conv.open_recommendation(sid, "budgets.R1")


# --------------------------------------------------------------------------- #
# 1. write_adr's left_out (p9)
# --------------------------------------------------------------------------- #

class TestTheLeftOutField:
    def test_each_line_is_recorded_in_the_adr(self, cards_pack) -> None:
        store, rs, sid = cards_pack
        notes = NoteSession(store)
        notes.call("record_needs", {"statements": "Remind me what is left after each job\nAnswer price questions"})
        out = notes.call("write_adr", {
            "title": "Design", "ladder_path": "1 simplicity; 2 capabilities", "decision": "one agent",
            "alternatives_rejected": "planning_tools: tasks are one step",
            "left_out": "planning_tools: none — tasks are one step\n"
                        "subagents: S2 — one helper would do; the work is not parallel"})
        assert not out.startswith("REFUSED"), out
        log = notes.read("decision-log.md")
        assert "- left out: planning_tools: none — tasks are one step\n" in log
        assert "- left out: subagents: S2 — one helper would do; the work is not parallel\n" in log

    def test_a_json_list_and_plain_hyphens_are_read_too(self, cards_pack) -> None:
        store, rs, sid = cards_pack
        notes = NoteSession(store)
        notes.call("record_needs", {"statements": "Remind me what is left after each job\nAnswer price questions"})
        out = notes.call("write_adr", {
            "title": "Design", "ladder_path": "1", "decision": "one agent", "alternatives_rejected": "x",
            "left_out": json.dumps(["planning_tools: none - tasks are one step",
                                    "rag_quality: s1, S2 -- no documents yet"])})
        assert not out.startswith("REFUSED"), out
        assert "- left out: rag_quality: S1, S2 — no documents yet\n" in notes.read("decision-log.md")

    @pytest.mark.parametrize("line", [
        "planning_tools — tasks are one step",
        "planning_tools: none",
        "planning_tools: none —   ",
        "teleport: none — not offered",
        "planning_tools: S9 — maybe",
        "planning_tools: none — a\nplanning_tools: S1 — b",
    ])
    def test_a_wrong_line_is_kept_as_written_and_is_never_refused(self, line) -> None:
        """Left_out is a free note. p9 refused the whole write for the first wrong line."""
        conv = _brain()
        out = _adr(conv, line)
        assert not out.startswith("REFUSED"), out
        assert len(conv.state.adrs) == 1

    def test_a_need_a_later_statement_replaced_is_kept_too(self) -> None:
        conv = _brain()
        conv.record("record_needs", {"statements": "Remind me after each visit (supersedes: S1)"})
        out = _adr(conv, "planning_tools: S1 — tasks are one step")
        assert not out.startswith("REFUSED"), out
        assert len(conv.state.adrs) == 1

    def test_the_native_description_says_how(self) -> None:
        from brain import document_tools
        desc = _flat(document_tools.write_adr.fn.__doc__)
        assert "left_out" in desc and "<card>: none - why" in desc and "<card>: <S IDs> - why" in desc
        fields = document_tools.write_adr.spec.input_model.model_fields
        assert "left_out" in fields and not fields["left_out"].is_required()


# --------------------------------------------------------------------------- #
# 2. The refusal offers the cheap path
# --------------------------------------------------------------------------- #

class TestTheNotesNeverHoldTheDesignCheck:
    """(G1). p9 refused a proposal while the decisions or the ADR named an optional card the design left out whose
    research topic was not opened, and offered "none, or open it". The notes are optional now: nothing in them is read by the
    design check, so every case below, which p9 refused, goes through. What a design CITES is still checked
    (tests/test_brain_p8.py, tests/test_ext_research.py)."""

    @pytest.mark.parametrize("left_out", [
        None,                                                              # names planning_tools, no line
        "planning_tools: S1 — a checklist in the reply is enough",         # tied to a need, topic unread
        "planning_tools: none — every task is one step",
        "subagents: none — the work is not parallel\nplanning_tools: S1 — a checklist in the reply is enough",
        "",
    ])
    def test_a_left_out_card_needs_no_reading(self, cards_pack, left_out) -> None:
        store, rs, sid = cards_pack
        conv = _brain()
        _reads(conv, sid)
        _adr(conv, left_out)
        assert _propose(conv, rs, sid) == ""

    def test_a_card_once_tied_to_a_need_may_be_ruled_out_unread(self, cards_pack) -> None:
        store, rs, sid = cards_pack
        conv = _brain()
        _reads(conv, sid)
        _adr(conv, "planning_tools: S1 — a checklist in the reply is enough")
        _adr(conv, "planning_tools: none — on second thought, nothing needs it")
        assert _propose(conv, rs, sid) == ""

    def test_decisions_that_name_cards_are_not_read_either(self, cards_pack) -> None:
        store, rs, sid = cards_pack
        conv = _brain()
        _reads(conv, sid)
        conv.record("design_decision", {"line": "No document search", "kind": "designer-added",
                                        "why": "rag_quality: the client has no documents"})
        _adr(conv, "subagents: S2 — one agent answers fast enough")
        assert _propose(conv, rs, sid) == ""

    def test_a_listed_card_the_design_turns_on_is_not_left_out(self, cards_pack) -> None:
        store, rs, sid = cards_pack
        conv = _brain()
        _reads(conv, sid)
        _adr(conv, "planning_tools: S1 — not needed")
        assert _propose(conv, rs, sid, {"planning_tools": True}) == ""

    def test_a_card_with_no_topic_in_the_pack_is_not_checked(self, cards_pack) -> None:
        store, rs, sid = cards_pack
        conv = _brain()
        _reads(conv, sid)
        _adr(conv, "skills: S2 — the answers need no procedures", rejected="skills")
        assert _propose(conv, rs, sid) == ""

    def test_no_pack_no_check(self, cards_pack) -> None:
        store, _, _ = cards_pack
        conv = _brain()
        _adr(conv)
        empty = ResearchStore(store.root / ".empty-platform")
        assert _propose(conv, empty, None) == ""

    def test_a_none_line_repeated_needs_no_reading(self, cards_pack) -> None:
        store, rs, sid = cards_pack
        conv = _brain()
        _reads(conv, sid)
        _adr(conv, "rag_quality: none — the client has no documents", rejected="a second agent")
        _adr(conv, "rag_quality: none — the client has no documents", rejected="a second agent")
        assert _propose(conv, rs, sid) == ""

# --------------------------------------------------------------------------- #
# 4. The p9 prompt asks for the lines, not for every id
# --------------------------------------------------------------------------- #

TOOLS = ["record_needs", "design_decision", "write_adr", "propose_spec", "update_briefing",
         "research_read"]


class TestThePrompt:
    def test_p9_asks_for_left_out_lines_and_says_none_needs_no_reading(self) -> None:
        prompt = _flat(render_system_prompt(stage="design", prompt_version="p9", tools=TOOLS))
        assert "write_adr's left_out" in prompt
        assert '"<id>: none — why"' in prompt and "no reading" in prompt
        assert "List only those you weighed" in prompt
        assert "by its id in the ADR's rejected alternatives" not in prompt
        assert "you opened the research topic of each capability you left out" not in prompt

    def test_p8_keeps_its_wording(self) -> None:
        prompt = _flat(render_system_prompt(stage="design", prompt_version="p8", tools=TOOLS))
        assert "by its id in the ADR's rejected alternatives" in prompt
        assert "left_out" not in prompt
