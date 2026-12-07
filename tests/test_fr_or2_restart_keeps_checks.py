"""FR-OR2 port for 02.02f: restart preserves every conversation design guard.

The old BrainHost/JSONL execution is retired. These five guarantees now use the
actual SDK, native READ tools, complete canonical messages and the real
compiler/research check. Raw history and a serialization/reload must agree;
unpaired interrupted reads grant no authority and rehydration runs no tool.
The actual Postgres/ASGI restart is exercised in clients/brain/test_asgi_brain.py.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

REPO = Path(__file__).resolve().parents[1]
for helper in (REPO / "tests" / "kernel" / "dispatch", REPO / "tests" / "kernel" / "compose",
               REPO / "tests" / "clients" / "brain"):
    if str(helper) not in sys.path:
        sys.path.insert(0, str(helper))
from test_brain_authority import _sdk
from brain import kernel as brain
from brain import records, draft_check
from agentogami.api import render_json
from brain.draft_check import check_draft
from agentogami.testing import brain_history_tools
from brain.records import brain_state
from brain.ext.research import ResearchStore, derive_snapshot_id, parse_pack_text
from brain.ext.workspace import WorkspaceStore

B14 = REPO / "tests" / "fixtures" / "research" / "pack-b14-budgets.js"


@pytest.fixture
def cards_pack(tmp_path, monkeypatch):
    # TEST FIXTURE, not research: give planning_tools a labelled budgets topic.
    data = parse_pack_text(B14.read_text(encoding="utf-8"))
    data["topics"]["planning_tools"] = json.loads(json.dumps(data["topics"]["budgets"]))
    data["meta"]["snapshot_id"] = derive_snapshot_id(data)
    path = tmp_path / "cards-pack.js"
    path.write_text("window.KB = " + json.dumps(data, ensure_ascii=False) + ";\n", encoding="utf-8")
    store = WorkspaceStore(tmp_path / "workspaces")
    research = ResearchStore(store.root / ".platform")
    research.copy_in(path, data["meta"]["snapshot_id"])
    monkeypatch.setenv("WORKSPACES_DIR", str(store.root))
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ROOT", str(REPO / "clients" / "brain"))
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", "restart-brain")
    monkeypatch.setenv("AGENTOGAMI_ENV", "dev")
    return store, research, data["meta"]["snapshot_id"]


NEED = ("record_needs", {"statements": "Remind me what is left after each job"})
READ_R1 = ("research_read", {"ref": "rec:budgets.R1"})
TIED = ("write_adr", {"title": "Design", "ladder_path": "1 simplicity; 2 capabilities",
    "decision": "one agent", "alternatives_rejected": "a second agent",
    "left_out": "planning_tools: S1 - a checklist in the reply is enough"})


def _check(snapshot):
    return ("check_spec", {"draft": json.dumps({"v": 1, "toggles": {},
        "system_prompt": "Answer from the price list.", "dials": {"max_cost_usd": 0.5},
        "research": {"snapshot_id": snapshot, "recommendations": ["budgets.R1"]}})})


def _script(steps):
    return [step if isinstance(step, str) else ModelResponse(parts=[ToolCallPart(
        step[0], step[1], tool_call_id="call-" + uuid4().hex)]) for step in steps]


def _source():
    return [brain_history_tools.record_needs, brain_history_tools.write_adr, brain.research_read, brain_history_tools.check_spec]


def _last_check(messages):
    return [json.loads(part.content) for message in messages if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, ToolReturnPart) and part.tool_name == "check_spec"][-1]


def _both_ways(before, after):
    first, _ = _sdk(_source(), _script(before))
    messages = asyncio.run(first())
    script = _script(after)
    straight, _ = _sdk(_source(), script, history=messages)
    canonical = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(messages))
    restarted, _ = _sdk(_source(), script, history=canonical)
    return _last_check(asyncio.run(straight())), _last_check(asyncio.run(restarted()))


class TestARestartChangesNothingTheChecksDecide:
    def test_an_adr_leaving_a_card_out_holds_no_check_and_a_restart_agrees(self, cards_pack):
        # (G1) removed the refusal a left-out card's ADR line used to hold (the notes are optional: tests/
        # test_he_fix_left_out.py); the check is the same straight through and after a restart.
        _, _, snapshot = cards_pack
        straight, restarted = _both_ways([NEED, READ_R1, TIED, _check(snapshot), "paused"],
                                         [READ_R1, _check(snapshot), "done"])
        assert straight["ok"] and straight["refusals"] == [], straight
        assert restarted == straight

    def test_a_recommendation_never_read_cannot_be_cited_and_a_restart_agrees(self, cards_pack):
        _, _, snapshot = cards_pack
        straight, restarted = _both_ways([NEED, "paused"], [_check(snapshot), "done"])
        assert not straight["ok"] and any("research_read" in r["message"] for r in straight["refusals"]), straight
        assert restarted == straight

    def test_a_recommendation_read_before_can_still_be_cited(self, cards_pack):
        _, _, snapshot = cards_pack
        straight, restarted = _both_ways([NEED, READ_R1, "paused"], [_check(snapshot), "done"])
        assert straight["ok"], straight
        assert restarted == straight

    def test_a_superseded_need_changes_nothing_the_check_decides_after_a_restart(self, cards_pack):
        _, _, snapshot = cards_pack
        revised = ("record_needs", {"statements": "Remind me what is left after each job, by email (supersedes: S1)"})
        straight, restarted = _both_ways([NEED, READ_R1, TIED, revised, "paused"], [_check(snapshot), "done"])
        assert straight["ok"] and straight["refusals"] == [], straight
        assert restarted == straight


class TestNothingRunsAgain:
    def test_the_restart_writes_nothing_and_runs_no_tool(self, cards_pack, monkeypatch):
        from clients.brain.snapshot import _snapshot
        store, _, _ = cards_pack
        run, model = _sdk(_source(), _script([NEED, READ_R1, TIED, "paused"]))
        messages = asyncio.run(run())
        before = _snapshot(store.root)
        def executed(*args, **kwargs):
            pytest.fail("restart executed a recorded tool")
        failing = [binding.model_copy(update={"fn": executed}) for binding in _source()]
        restored = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(messages))
        state = brain_state(restored)
        assert state.needs == "- [S1] Remind me what is left after each job"
        assert len(state.adrs) == 1 and len(state.opened) == 1
        # Rehydrating the canonical history into a fresh run replays no tool: every body fails if it is executed.
        rehydrate, reopened = _sdk(failing, _script(["done"]), history=restored)
        assert brain_state(asyncio.run(rehydrate())) == state and len(reopened.requests) == 1
        assert _snapshot(store.root) == before and len(model.requests) == 4
        assert [p.tool_name for m in restored if isinstance(m, ModelResponse)
                for p in m.parts if isinstance(p, ToolCallPart)] == ["record_needs", "research_read", "write_adr"]

    def test_a_read_the_crash_cut_off_counts_for_nothing(self, cards_pack):
        from pydantic_ai.exceptions import UserError
        _, _, snapshot = cards_pack
        first, _ = _sdk(_source(), _script([NEED, "paused"]))
        messages = asyncio.run(first())
        messages.append(ModelResponse(parts=[ToolCallPart("research_read", {"ref": "rec:budgets.R1"},
            tool_call_id="cut-off-read")], state="incomplete"))
        canonical = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(messages))
        assert not brain_state(canonical).opened
        restarted, model = _sdk(_source(), _script([_check(snapshot), "done"]), history=canonical)
        with pytest.raises(UserError, match="unprocessed tool calls"):
            asyncio.run(restarted())
        assert model.requests == []
        # The real dry-run gate also rejects this canonical, unpaired evidence;
        # neither the SDK nor note replay turns a crash's pending read into success.
        report = json.loads(render_json(check_draft(_check(snapshot)[1]["draft"], messages=tuple(canonical))))
        assert not report["ok"] and any("budgets.R1" in r["message"] for r in report["refusals"])
        assert any("research_read" in r["message"] for r in report["refusals"])
