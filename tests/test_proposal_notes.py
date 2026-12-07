"""The honesty notes the native proposal's result carries to the brain (05.74 regression fix; coordinator ruling).

The legacy `propose_spec` appended facts about the build to its reply so the brain could tell the client, before they confirm: why a
capability was added on its own, how sure the research is, what the engine table says, the dials with no research default, whether
the agent reaches anyone outside its chat, the scheduler that is not running, what the memory store holds, the capabilities that give
the agent nothing, what the ADR leaves out, and the closing summary's facts. 05.74 dropped them with the factory. They live in
`ext/brain/proposal_notes.py` and the native proposal returns them in its result's `note`. These are the reply-text cases of
tests/test_honesty_p7.py, test_brain_p8.py, test_he_fix_left_out.py, test_he_fix_always_on.py, test_he_fix_plan_first.py and
test_engine_table.py, restored against that path."""
from __future__ import annotations

import json
import re
from types import MappingProxyType, SimpleNamespace

import pytest

from agentogami.buildspec_schema import REQUIRES_BASIS, resolve
from brain import facts
from brain.build import BrainBuildDestination
from brain.proposal import BrainProposalDestination
from brain.proposal_notes import proposal_notes
from brain.ext.research import research_handlers
from brain.ext.workspace import WorkspaceStore
from tests.native_brain import Conversation
from tests.test_brain_p8 import B14_ID, cards_pack, platform  # noqa: F401  (fixtures)
from tests.test_engine_table import table_pack  # noqa: F401  (fixture)


def notes(rs, toggles=None, recs=None, sid=B14_ID, conv=None, **extra) -> str:
    """The notes for a design, flattened. `resolve` of the design as written: the platform fields a test sets (a store path) reach
    the notes the way a hosted design's would."""
    spec = {"v": 1, "toggles": toggles or {}, "system_prompt": "Answer from the handbook.", **extra}
    if recs is not None:
        spec["research"] = {"snapshot_id": sid, "recommendations": recs}
    state = (conv or Conversation()).state
    return " ".join(proposal_notes(resolve(spec), state, rs).split())


# --------------------------------------------------------------------------- #
# h — why a capability was added on its own
# --------------------------------------------------------------------------- #

def test_h_the_reason_and_basis_of_each_auto_card_reach_the_brain(platform) -> None:
    _, rs = platform
    out = notes(rs, {"rag_quality": True})
    assert "external_memory" in out and "required by rag_quality" in out
    assert f"(basis: {REQUIRES_BASIS})" in out
    assert "separate" in out and "never guess" in out
    assert "Say the rule is our design, not current research." in out


def test_h_no_auto_card_no_auto_text(platform) -> None:
    _, rs = platform
    assert "required by" not in notes(rs, {"planning_tools": True})


# --------------------------------------------------------------------------- #
# e — the labels of what is cited, the table, the dials with no default
# --------------------------------------------------------------------------- #

def test_e_each_cited_recommendation_s_labels_travel_with_the_proposal(platform) -> None:
    _, rs = platform
    conv = Conversation()
    assert not conv.read(research_handlers(rs), "rec:budgets.R1").is_error
    out = notes(rs, recs=["budgets.R1"], conv=conv)
    assert "budgets.R1" in out and "Medium confidence" in out and "Our design" in out
    assert "the single governor is reasoned" in out              # its confidence_why
    assert "plain words" in out


def test_e_an_id_the_brain_never_read_shows_no_labels_rather_than_inventing_them(platform) -> None:
    _, rs = platform
    out = notes(rs, recs=["budgets.R1"])
    assert "budgets.R1 (no name shown): confidence not shown; basis: not shown" in out


def test_e_no_default_yet_is_named_never_agreement(platform) -> None:
    _, rs = platform
    out = notes(rs, recs=["budgets.R1"])
    assert "The research gives no default for budgets/max_tokens_hard, budgets/max_turns, budgets/subagent_budget (\"No default" in out
    assert "No default yet" in out
    assert "max_cost_usd" not in out                              # that one has a default
    assert re.search(r"never .{0,40}research agree", out)


def test_b_the_engine_table_explains_each_cited_id(table_pack) -> None:
    _, rs, sid = table_pack
    conv = Conversation()
    proposals = rs.reader().proposals()
    for rid in ("external_memory.R2", "planning_tools.R2", "budgets.R1"):
        conv.open_recommendation(sid, rid, [("name", proposals[rid][1]["name"])])
    out = notes(rs, {"external_memory": True}, ["external_memory.R2", "planning_tools.R2", "budgets.R1"], sid, conv)
    assert "What this build does for each id you cite (the engine table: our design, from the G3 review, not research): " in out
    assert "external_memory.R2: long-term memory (external_memory), on — C2 Recall only what matters, under a cap: meets" in out
    assert ("planning_tools.R2: background only — the engine table has no row for it, so it is never the reason a capability "
            "is on") in out
    assert "budgets.R1: always on — C1 Enforce every cap at one checkpoint: meets" in out


# --------------------------------------------------------------------------- #
# d, a, memory — facts about what was built
# --------------------------------------------------------------------------- #

def test_d_an_agent_without_outward_tools_is_told_so(platform) -> None:
    _, rs = platform
    out = notes(rs)
    assert "no tool that reaches anyone outside its chat" in out
    assert re.search(r"must not (say|claim) it sent, forwarded", out)


def test_d_a_registered_tool_is_the_only_way_out(platform) -> None:
    _, rs = platform
    out = notes(rs, registered_tools=["send_quote"])
    assert "Only the agent's registered or connected tools reach anyone outside its chat" in out
    assert "no tool that reaches anyone" not in out


def test_a_a_schedule_card_is_flagged_not_running(platform) -> None:
    _, rs = platform
    out = notes(rs, {"proactive_triggers": True}, store_path="x.jsonl")
    assert "proactive_triggers is not running in this build" in out and "never promise" in out
    assert "not running in this build" not in notes(rs, {"planning_tools": True})


def test_memory_says_what_the_store_holds(platform) -> None:
    _, rs = platform
    out = notes(rs, {"external_memory": True})
    assert "remember / recall / forget" in out and "only the facts" in out


def test_capabilities_that_give_the_agent_nothing_are_named(platform) -> None:
    _, rs = platform
    assert "the spec names no skills folder" in notes(rs, {"skills": True})
    assert "the spec lists none, so the agent gets no helper tool" in notes(rs, {"subagents": True})
    assert "nothing to search" not in notes(rs, {"rag_quality": True})     # the brain can load documents


# --------------------------------------------------------------------------- #
# the closing summary's facts
# --------------------------------------------------------------------------- #

def test_the_closing_summary_facts_are_there_and_say_what_is_gated(platform) -> None:
    _, rs = platform
    out = notes(rs, {"inwindow_memory": True})
    assert "For your closing summary, say these in plain words:" in out
    assert ("Always on: deleting, running commands, patching files, payments and deployments need a person's yes, and with no "
            "one to ask they do not run; the agent's own notes (task list) are saved") in out
    assert "Who can reach it: only people who send it messages on this platform" in out
    assert "customers cannot reach it" in out
    assert "can change or delete something" not in out


def test_the_closing_summary_carries_the_spending_cap(platform) -> None:
    _, rs = platform
    assert "every run stops at its spending cap ($2.50 a run)" in notes(rs, dials={"max_cost_usd": 2.5})
    assert "every run stops at its spending cap ($5.00 a run)" in notes(rs)


def test_the_closing_summary_says_plan_first_is_asked_not_enforced(platform) -> None:
    _, rs = platform
    assert "plan-first mode is asked of the agent but not enforced in this build" in notes(rs, {"planning_tools": True})
    assert "plan-first" not in notes(rs, {"inwindow_memory": True})


def test_the_helpers_limits_are_stated_from_the_engine(platform) -> None:
    _, rs = platform
    helpers = [{"name": "checker", "description": "checks totals", "tools": []}]
    out = notes(rs, {"subagents": True}, subagents=helpers)
    assert "Helpers' limits:" in out and "the agent's own approval step, never a looser one" in out


# --------------------------------------------------------------------------- #
# "What it won't do": the latest ADR's left-out lines
# --------------------------------------------------------------------------- #

def _adr(conv, left_out):
    return conv.record("write_adr", {"title": "Design", "ladder_path": "1 simplicity; 2 capabilities", "decision": "one agent",
                                     "alternatives_rejected": "x", "left_out": left_out})


def test_the_left_out_lines_reach_what_it_wont_do(cards_pack) -> None:
    _, rs, sid = cards_pack
    conv = Conversation()
    conv.record("record_needs", {"statements": "Remind me what is left after each job\nAnswer price questions"})
    _adr(conv, "planning_tools: none — every task is one step.\nsubagents: S2 — one agent answers fast enough")
    out = notes(rs, conv=conv)
    assert "What it won't do" in out
    assert "planning (planning_tools): serves no stated need — every task is one step" in out
    assert "helpers (subagents): could serve S2, left out — one agent answers fast enough" in out
    assert "step.." not in out


def test_a_left_out_card_the_design_turns_on_is_not_listed(cards_pack) -> None:
    _, rs, sid = cards_pack
    conv = Conversation()
    conv.record("record_needs", {"statements": "Remind me what is left after each job"})
    _adr(conv, "planning_tools: S1 — not needed")
    assert "What it won't do" not in notes(rs, {"planning_tools": True}, conv=conv)


def test_nothing_is_added_with_no_left_out_lines(platform) -> None:
    _, rs = platform
    assert "What it won't do" not in notes(rs)


# --------------------------------------------------------------------------- #
# the wiring: the native proposal's result carries them
# --------------------------------------------------------------------------- #

def _action(wid, spec, key="notes-1"):
    return SimpleNamespace(idempotency_key=key, prepared=SimpleNamespace(
        tool="propose_spec", tool_version="1", resource_key=f"brain:workspace:{wid}:proposal",
        args=MappingProxyType({"spec": json.dumps(spec)})))


def _run_tool(destination, action, messages, monkeypatch):
    import asyncio
    from brain import draft_check, proposal
    monkeypatch.setattr(draft_check, "check_draft", lambda *a, **k: SimpleNamespace(ok=True))
    ctx = SimpleNamespace(deps=destination, _messages=messages)
    return asyncio.run(proposal._execute(action, ctx))


def test_the_native_proposal_result_carries_the_notes_and_a_replay_returns_them_unchanged(tmp_path, monkeypatch) -> None:
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainProposalDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    spec = {"v": 1, "toggles": {"external_memory": True}, "system_prompt": "Answer briefly.", "dials": {"max_cost_usd": 0.5}}
    action = _action(wid, spec)
    first = _run_tool(destination, action, ("history",), monkeypatch)
    note = json.loads(first.model_result)["note"]
    assert "For your closing summary, say these in plain words:" in note
    assert "no tool that reaches anyone outside its chat" in note
    assert "remember / recall / forget" in note
    again = _run_tool(destination, action, ("history",), monkeypatch)
    assert again.model_result == first.model_result
    assert json.loads(first.model_result)["spec_hash"].startswith("sha256:")


def test_a_refused_draft_returns_the_report_and_no_notes(tmp_path, monkeypatch) -> None:
    import asyncio
    from brain import draft_check, proposal
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainProposalDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    monkeypatch.setattr(draft_check, "check_draft", lambda *a, **k: SimpleNamespace(ok=False, model_dump_json=lambda **_: "{}",
                                                                                   model_dump=lambda **_: {"ok": False}))
    outcome = asyncio.run(proposal._execute(_action(wid, {"v": 1, "toggles": {}}), SimpleNamespace(deps=destination, _messages=("h",))))
    assert "closing summary" not in str(outcome.model_result)
