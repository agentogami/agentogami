"""HE final-review prompt Part D1 (2026-10-05): the pack sync to b16, snapshot ``6f4f1b28a039a2b6``
(HE ``pilot/2026-09-27`` @ ``e405d86``, ``views/app/data.js`` only). (owner): product, keep.

The platform's research was switched by the copy-in step (``python -m brain.ext.research copy-in``); b16 changes only the r19
plan boundary (the titles, summaries and ``affects`` of ``planning_tools`` and ``inwindow_memory``). Two things followed from it,
and both are product behaviour, not the G7 runner's:

  * what the design assistant relies on names b16: the engine table is linked from it, so its rows are the ones the b16 pack's
    recommendations carry;
  * a record names the pack its own run used, never the pack that is active later: a saved proposal states the snapshot it was
    checked against, and a replay of it states the same one after the active pack has moved.

05.74 retired ``scripts/g7_run.py`` (its ``ACTIVE_SNAPSHOT`` pin and its scoring sheet), so these two cases, which used to assert the
runner's pin and its sheet's pack line, now assert the same two properties of the native path.
"""
from __future__ import annotations

import json
from types import MappingProxyType, SimpleNamespace

from brain import engine_table
from brain.build import BrainBuildDestination
from brain.proposal import BrainProposalDestination
from brain.ext.research import ResearchStore
from brain.ext.workspace import WorkspaceStore
from tests.test_brain_p8 import B14, B14_ID
from tests.test_ext_research import PACK_B, B_ID

B16 = "6f4f1b28a039a2b6"


def test_the_engine_table_is_linked_from_b16() -> None:
    table = engine_table.load()
    assert table["linked_from"]["snapshot_id"] == B16
    assert table["linked_from"]["snapshot_id"] != "51999a6618cdbbb2"        # b14, the pack it was linked from before


def test_a_saved_proposal_names_the_pack_it_was_checked_against(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    research = ResearchStore(store.root / ".platform")
    research.copy_in(B14, B14_ID)
    wid = store.create("t1")
    destination = BrainProposalDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    spec = {"v": 1, "toggles": {}, "system_prompt": "Answer briefly.", "dials": {"max_cost_usd": 0.5},
            "research": {"snapshot_id": B14_ID, "recommendations": ["budgets.R1"]}}
    action = SimpleNamespace(idempotency_key="pack-1", prepared=SimpleNamespace(
        tool="propose_spec", tool_version="1", resource_key=f"brain:workspace:{wid}:proposal",
        args=MappingProxyType({"spec": json.dumps(spec)})))
    first = json.loads(destination.execute(action).model_result)
    assert first["research"]["snapshot_id"] == B14_ID and first["provisional"] is False
    research.copy_in(PACK_B, B_ID)                                  # the active pack moves on
    assert research.active_id() == B_ID
    again = json.loads(destination.execute(action).model_result)    # a replay of the same call
    assert again["research"]["snapshot_id"] == B14_ID, "a replay must not take the pack that is active now"
    assert json.loads(store.read_file(wid, "design/proposed-spec.json"))["research"]["snapshot_id"] == B14_ID


def test_a_proposal_that_cites_no_pack_says_so_rather_than_naming_one(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ResearchStore(store.root / ".platform").copy_in(B14, B14_ID)
    wid = store.create("t1")
    destination = BrainProposalDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    action = SimpleNamespace(idempotency_key="pack-2", prepared=SimpleNamespace(
        tool="propose_spec", tool_version="1", resource_key=f"brain:workspace:{wid}:proposal",
        args=MappingProxyType({"spec": json.dumps({"v": 1, "toggles": {}, "system_prompt": "Answer briefly.",
                                                    "dials": {"max_cost_usd": 0.5}})})))
    result = json.loads(destination.execute(action).model_result)
    assert result["research"] is None and result["provisional"] is True and result["gap"] == "no research cited"
