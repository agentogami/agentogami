"""Lane B: make the delivered agents the Compose stack serves (the ladder's own design session, then the 05.44 export).

The design session is the ladder's (`tests/ladder/ladder_design.py`): a scripted designer on the real kernel, the client's
purpose and profile cards, the approved build, the 04.98 self-test with the safety pack, the spec review, Deliver and the
export. This file only runs it for rung 1 (FAQ chatbot) and rung 2 (knowledge assistant with pages and a document) and unpacks
each exported project under `$E2E_B_EXPORT_DIR/<client>/` for `stack/make_delivered.py`. Without E2E_B_EXPORT_DIR it unpacks into the
test's own temporary folder, so the full suite still proves the design session, the self-test and the export (a skip there is a
failure under AGENTOGAMI_REQUIRE_POSTGRES); lane B sets the variable to the folder its stack reads.

    tests_e2e/lane_b/pytest.sh tests_e2e/test_lane_b_export_project.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT / "tests", ROOT / "tests" / "ladder", ROOT / "tests" / "hosts"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: E402,F401  (fixtures)
from test_api import no_network  # noqa: E402,F401  (fixture)

import ladder_design  # noqa: E402
from rungs import RUNG1, RUNG2  # noqa: E402
from agentogami.testing.db import run_async  # noqa: E402

pytest_plugins = ("agentogami.testing.pytest_plugin",)
pytestmark = [pytest.mark.postgres]


@pytest.mark.parametrize("rung", [RUNG1, RUNG2], ids=["faq", "knowledge"])
def test_export_a_delivered_project(rung, brain_api_db, brain_client, tmp_path):
    target = os.environ.get("E2E_B_EXPORT_DIR") or tmp_path / "export"
    outcome = run_async(ladder_design.Session(rung, brain_api_db, brain_client, tmp_path).run())
    assert outcome.export, f"the rung was not exported: {outcome.notes.get('export_refusal')}"
    project = ladder_design.unpack(outcome.export, Path(target) / rung.client)
    assert (project / "agent.yaml").is_file()
