"""G7-R2 — the hosted public BuildSpec accepts ``research`` (honesty round, 2026-10-04).

The owner's answer to the G7 checkpoint, item 3: "the hosted public spec accepts research, per the G7 plan". The plan: the contract
first (PLATFORM-CONTRACTS section 8, "The hosted public BuildSpec, v1": an additive, optional key under ``v: 1``), then these attack
tests, then ``research`` joins the public and durable key sets. Hosted mode must check and stamp the block, and every
platform-managed key stays refused.

05.73: the legacy server's `/v1/agents` dry run and standalone routes, the archetype catalog and restart rehydration are deleted
(the dry-run and archetype cases and the rehydration case retire; the durable-key assertion of the last survives below). The rules
live in `ext/brain/hosted_spec.py` and `ResearchStore`, which stay; these cases call them directly and drive builds through the
governed kernel build harness (`tests/kernel_builds.py`).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentogami.buildspec_schema import BuildSpecError, resolve
from brain.hosted_spec import _compile_workspace_proposal, _hosted_durable_spec, _hosted_public_spec
from brain.ext.research import ResearchStore
from brain.ext.workspace import WorkspaceStore
from agentogami.testing.brain_build import _BindOnlyHost
from tests.kernel_builds import kernel_builds  # noqa: F401  (fixture)

FIX = Path(__file__).resolve().parent / "fixtures" / "research"
PACK_A = FIX / "pack-r17-budgets.js"
PACK_B = FIX / "pack-r16-budgets.js"
A_ID = "5d77445a3e406ebf"
B_ID = "1efc3db9b6ee5191"


@pytest.fixture()
def store(tmp_path):
    return WorkspaceStore(tmp_path / "workspaces")


def _platform(store: WorkspaceStore) -> ResearchStore:
    return ResearchStore(store.root / ".platform")


def _proposal(store: WorkspaceStore, spec: dict) -> str:
    ws_id = store.create("acct-owner")
    store.write_file(ws_id, "design/proposed-spec.json", json.dumps(spec), "brain")
    return ws_id


def _spec(research) -> dict:
    return {"v": 1, "toggles": {"planning_tools": True}, "system_prompt": "Answer from the handbook.", "research": research}


@pytest.mark.postgres
def test_a_hosted_confirm_with_research_is_built_and_stamped(store, kernel_builds) -> None:
    _platform(store).copy_in(PACK_A, A_ID)
    spec = _spec({"snapshot_id": A_ID, "recommendations": ["budgets.R1"]})
    ws_id = _proposal(store, spec)
    assert _hosted_public_spec(spec)["research"] == spec["research"]     # the public set accepts the block
    built = kernel_builds(store, _BindOnlyHost()).build(ws_id, spec, "r-ok")
    assert built["version"] == 1
    current = store.current_spec(ws_id)
    assert current["research"] == {"snapshot_id": A_ID, "recommendations": ["budgets.R1"]}
    _hosted_durable_spec(current)                  # the durable set accepts it too
    stamp = store.spec_provenance(ws_id, store.status(ws_id)["spec_current"])["research"]
    assert stamp["snapshot_id"] == A_ID and stamp["active_snapshot_id"] == A_ID
    assert stamp["recommendations"] == ["budgets.R1"] and stamp["stale"] is False
    assert stamp["corrections_known"] == len(_platform(store).corrections())


@pytest.mark.parametrize("research, says", [
    ({"snapshot_id": A_ID, "recommendations": ["budgets.R1"], "note": "x"}, "unknown research key"),
    ({"snapshot_id": "not-hex", "recommendations": []}, "16-hex snapshot id"),
    ({"snapshot_id": A_ID, "recommendations": ["budgets R1"]}, "recommendation ids like"),
    ({"snapshot_id": A_ID, "recommendations": "budgets.R1"}, "recommendation ids like"),
    ("budgets.R1", "research must be an object"),
])
def test_a_malformed_block_is_refused_with_the_shape(store, research, says) -> None:
    _platform(store).copy_in(PACK_A, A_ID)
    ws_id = _proposal(store, _spec(research))
    before = store.status(ws_id)
    with pytest.raises(BuildSpecError) as refusal:
        _compile_workspace_proposal(store, ws_id, store.read_file(ws_id, "design/proposed-spec.json"), hosted=True)
    assert says in str(refusal.value)
    assert store.status(ws_id)["spec_current"] is None and store.status(ws_id) == before
    with pytest.raises(BuildSpecError, match=says):
        resolve(_spec(research))               # the shape is the compiler's; the public key set only names the keys


@pytest.mark.postgres
def test_a_design_citing_a_non_active_snapshot_is_stamped_stale(store, kernel_builds) -> None:
    rs = _platform(store)
    rs.copy_in(PACK_B, B_ID)
    rs.copy_in(PACK_A, A_ID)                       # A is active, the design cites B
    keys = {c["key"] for c in rs.corrections()}
    spec = _spec({"snapshot_id": B_ID, "recommendations": ["budgets.R1"]})
    ws_id = _proposal(store, spec)
    assert kernel_builds(store, _BindOnlyHost()).build(ws_id, spec, "r-st")["version"] == 1
    stamp = store.spec_provenance(ws_id, store.status(ws_id)["spec_current"])["research"]
    assert stamp["stale"] is True and stamp["active_snapshot_id"] == A_ID
    assert {c["key"] for c in rs.corrections()} == keys


@pytest.mark.postgres
def test_a_cited_design_is_refused_while_the_corrections_cannot_be_read(store, kernel_builds) -> None:
    rs = _platform(store)
    rs.copy_in(PACK_A, A_ID)
    with rs.corrections_path.open("a", encoding="utf-8") as f:
        f.write("{corrupt\n")
    spec = _spec({"snapshot_id": A_ID, "recommendations": ["budgets.R1"]})
    ws_id = _proposal(store, spec)
    host = _BindOnlyHost()
    builds = kernel_builds(store, host)
    request = builds.prepare(ws_id, spec, "r-cx")
    builds.approve(request)
    observed = builds.finish(request)
    assert observed["operation"]["status"] == "unknown"
    assert observed["approval"]["status"] == "consumed"
    assert observed["operation"]["receipt"] is None or observed["operation"]["receipt"].get("destination") is None
    assert not list((store._find(ws_id) / "design" / "spec").glob("v*.json"))
    assert not (store._find(ws_id) / "design" / "spec-provenance").exists()
    assert store.status(ws_id)["spec_current"] is None and not host.resident


@pytest.mark.parametrize("field, value", [
    ("store_path", "transcripts/client.jsonl"), ("sandbox", {"tier": "none"}),
    ("dials", {"max_turns": 1}), ("enabled_cards", []), ("auto_enabled", []),
    ("registered_tools", []), ("memory_path", "memory/x.jsonl"), ("tenant", "other"),
])
def test_platform_keys_are_still_refused_beside_research(store, field, value) -> None:
    _platform(store).copy_in(PACK_A, A_ID)
    spec = {**_spec({"snapshot_id": A_ID, "recommendations": ["budgets.R1"]}), field: value}
    ws_id = _proposal(store, spec)
    before = store.status(ws_id)
    with pytest.raises(BuildSpecError) as refusal:
        _compile_workspace_proposal(store, ws_id, store.read_file(ws_id, "design/proposed-spec.json"), hosted=True)
    message = str(refusal.value)
    # only the platform key is named for removal; research is among what is accepted
    assert message.endswith(f"remove platform-managed field(s): {field}"), message
    assert "system_prompt, and research" in message
    assert store.status(ws_id)["spec_current"] is None and store.status(ws_id) == before
