"""G7-R2a (2026-10-05): a client-written spec that cites research recommendation ids its snapshot does not carry is refused before
anything is built (moved from tests/test_g7_r2a_confirm_ids.py, which drove the deleted legacy server, 05.73).

The native build destination (`hosts/buildspec_destination.py:_KernelBuildDestination._manifest`) is the one place that reads the
proposal bytes a person approved; it runs `ext.research.unknown_recommendations` against the cited snapshot (else the active one)
before it compiles, so a refusal precedes the approval's effect and writes no version, stamp, confirmation or agent. These cases
drive that check with the real store and the real packs. The full approval-to-build journey is
`tests/hosts/test_kernel_build_native.py` and `tests/hosts/test_durable_buildspec.py`."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentogami.buildspec_schema import BuildSpecError
from brain.ext.research import ResearchStore, unknown_recommendations
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.buildspec_destination import _KernelBuildDestination

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "research"
PACK_A = FIX / "pack-r17-budgets.js"
PACK_B = FIX / "pack-r16-budgets.js"
A_ID = "5d77445a3e406ebf"
B_ID = "1efc3db9b6ee5191"


def _spec(sid: str, recs: list[str]) -> str:
    return json.dumps({"v": 1, "toggles": {"planning_tools": True}, "system_prompt": "Answer from the handbook.",
                       "research": {"snapshot_id": sid, "recommendations": recs}})


def _destination(tmp_path):
    """The destination's manifest check needs only the store root; nothing else is read before it refuses."""
    store = WorkspaceStore(tmp_path / "workspaces")
    destination = object.__new__(_KernelBuildDestination)
    destination.store = store
    return store, destination


@pytest.mark.parametrize("recs, unknown", [
    (["budgets.R9"], ["budgets.R9"]),                                  # no such id
    (["budgets.R1", "planning_tools.R1"], ["planning_tools.R1"]),      # a real card, not in this pack
    (["budgets.R1", "zz.R1", "budgets.R7"], ["budgets.R7", "zz.R1"]),  # several, named sorted
])
def test_a_client_written_spec_citing_an_unknown_id_is_refused_naming_the_ids_and_the_snapshot(tmp_path, recs, unknown) -> None:
    store, destination = _destination(tmp_path)
    ResearchStore(store.root / ".platform").copy_in(PACK_A, A_ID)
    with pytest.raises(BuildSpecError) as refusal:
        destination._manifest(_spec(A_ID, recs))
    assert A_ID in str(refusal.value) and ", ".join(unknown) in str(refusal.value)


def test_a_stale_spec_is_checked_against_its_own_snapshot(tmp_path) -> None:
    store, destination = _destination(tmp_path)
    research = ResearchStore(store.root / ".platform")
    research.copy_in(PACK_B, B_ID)
    research.copy_in(PACK_A, A_ID)                    # A active; the design cites B, which is on file
    with pytest.raises(BuildSpecError) as refusal:
        destination._manifest(_spec(B_ID, ["budgets.R9"]))
    assert B_ID in str(refusal.value) and "budgets.R9" in str(refusal.value)
    assert unknown_recommendations(json.loads(_spec(B_ID, ["budgets.R1"])), platform_dir=store.root / ".platform") == (B_ID, [])


def test_the_helper_names_unknown_ids_against_the_stamp_s_pack(tmp_path) -> None:
    rs = ResearchStore(tmp_path / ".platform")
    platform = tmp_path / ".platform"
    spec = {"research": {"snapshot_id": A_ID, "recommendations": ["budgets.R9", "budgets.R1"]}}
    assert unknown_recommendations(spec, platform_dir=platform) == (None, [])  # no pack yet
    rs.copy_in(PACK_A, A_ID)
    assert unknown_recommendations(spec, platform_dir=platform) == (A_ID, ["budgets.R9"])
    assert unknown_recommendations({"v": 1}, platform_dir=platform) == (None, [])
    assert unknown_recommendations({"research": {"snapshot_id": A_ID, "recommendations": []}},
                                   platform_dir=platform) == (None, [])
    # a cited snapshot that is not on file: checked against the active one, which is named
    ghost = {"research": {"snapshot_id": "0123456789abcdef", "recommendations": ["budgets.R9"]}}
    assert unknown_recommendations(ghost, platform_dir=platform) == (A_ID, ["budgets.R9"])
