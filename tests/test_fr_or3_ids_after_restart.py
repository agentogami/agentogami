"""Outside review of 9c92ad3 (2026-10-06): a restarted process never reuses a restored id
(card: context_model, branded ids; persistence_recovery).

Found by the outside reviewer, reproduced at 9c92ad3 with separate processes: ``new_id``
counts from zero in every process (``types.py``), and loading a transcript never moved
the count. The transcript store keeps one message per id, so a message written after a
restart under a reused id REPLACED the restored one (``persistence.py``, ``append`` and
``_read_file``): one restart and one turn lost "My shop sells tea"; two restarts lost the
ADR that blocked a design, and the same design was accepted. The restart tests of FR-OR2
ran inside one process, where the count goes on, so they could not see it. The defect
predates this round; F5's restore across restarts made it reachable.

Contract: every message read back keeps its id and a message written after a restart never
replaces a restored one. The legacy per-process id counter that was the defect's cause
(``types.new_id`` / ``advance_ids``, with its four unit cases) was retired in 05.74: the kernel
mints no sequence ids per process (its ids are UUIDs), so the restart cases below, on the
brain's real store, are what remains of this file; one test runs real separate processes.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client

from brain.ext.research import ResearchStore, derive_snapshot_id, parse_pack_text
from brain.ext.workspace import WorkspaceStore

REPO = Path(__file__).resolve().parents[1]
B14 = REPO / "tests" / "fixtures" / "research" / "pack-b14-budgets.js"


class TestAProcessRestart:

    @pytest.mark.postgres
    def test_the_designer_keeps_every_earlier_message(self, brain_api_db, brain_client, tmp_path, monkeypatch) -> None:
        from clients.brain.test_asgi_brain import assert_canonical_reopen
        assert_canonical_reopen(brain_api_db, brain_client, tmp_path, monkeypatch)


@pytest.fixture()
def cards_pack(tmp_path):
    """TEST FIXTURE, built here, not research: the labelled b14 budgets subset with its
    budgets topic copied under planning_tools (as in tests/test_fr_or2_restart_keeps_checks.py)."""
    data = parse_pack_text(B14.read_text(encoding="utf-8"))
    data["topics"]["planning_tools"] = json.loads(json.dumps(data["topics"]["budgets"]))
    data["meta"]["snapshot_id"] = derive_snapshot_id(data)
    path = tmp_path / "cards-pack.js"
    path.write_text("window.KB = " + json.dumps(data, ensure_ascii=False) + ";\n",
                    encoding="utf-8")
    store = WorkspaceStore(tmp_path / "workspaces")
    rs = ResearchStore(store.root / ".platform")
    rs.copy_in(path, data["meta"]["snapshot_id"])
    return store, rs, data["meta"]["snapshot_id"]




@pytest.mark.postgres
def test_two_restarts_keep_the_adr_and_the_same_check_answer(cards_pack, brain_api_db, brain_client, tmp_path) -> None:
    from clients.brain.test_asgi_brain import assert_adr_survives_three_opens
    _store, _research, snapshot = cards_pack
    assert_adr_survives_three_opens(brain_api_db, brain_client, tmp_path, snapshot)




@pytest.mark.postgres
@pytest.mark.slow
def test_a_real_process_restart_keeps_the_earlier_messages(pg_schema, brain_client, tmp_path) -> None:
    from clients.brain.test_journeys_stage2 import assert_hard_kill_resume
    assert_hard_kill_resume(pg_schema, brain_client, tmp_path)
