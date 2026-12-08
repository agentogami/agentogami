"""Lane B: the runtime and delivery journey in a real browser against the running `e2e-b` Compose stack.

The specs are Playwright (TypeScript) in `tests_e2e/lane_b/specs/`, one file per journey; this file runs each as one pytest test, so a
red journey is a red test with its output. Nothing here starts a stack: the stack is the operator's (it holds the offline gateway,
the brain host with its Postgres, and two delivered agents), brought up with

    tests_e2e/lane_b/stack/stack.sh build        # image + UI of this tree (once, or after a change)
    tests_e2e/lane_b/pytest.sh tests_e2e/test_lane_b_export_project.py     # export the delivered agents (E2E_B_EXPORT_DIR)
    tests_e2e/lane_b/stack/stack.sh up
    E2E_B_RUN=1 pytest tests_e2e/test_lane_b_runtime_browser.py

and taken down with `tests_e2e/lane_b/stack/stack.sh down -v`. Without `E2E_B_RUN=1`, or without a healthy stack, every test skips.
Screenshots go to `$E2E_B_HOME/screens/`, the step ledger (PASS/FAIL per step) to `$E2E_B_HOME/logs/ledger.jsonl`.
"""
from __future__ import annotations

import os
import subprocess
import urllib.request
from pathlib import Path

import pytest

LANE = Path(__file__).resolve().parent / "lane_b"
SPECS = sorted(path.name for path in (LANE / "specs").glob("[0-9][0-9]-*.spec.ts"))
pytestmark = [pytest.mark.ring3]


def _stack_up() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:28100/api/healthz", timeout=3) as reply:
            return reply.status == 200
    except OSError:
        return False


@pytest.mark.parametrize("spec", SPECS)
def test_lane_b_journey(spec: str) -> None:
    if os.environ.get("E2E_B_RUN") != "1":
        pytest.skip("E2E_B_RUN=1 runs the lane B browser journeys against the running e2e-b stack")
    if not _stack_up():
        pytest.skip("the e2e-b stack is not up (tests_e2e/lane_b/stack/stack.sh up)")
    done = subprocess.run([str(LANE / "run.sh"), f"specs/{spec}"], capture_output=True, text=True, timeout=3600, check=False)
    assert done.returncode == 0, (done.stdout + done.stderr)[-6000:]
