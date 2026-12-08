"""05.22: the default Playwright config (ui/playwright.config.ts) on the one host with a scripted model.

The config starts tests_e2e/serve_offline.py and the vite dev server itself, on the ports given here, and runs
`ui/e2e/studio.spec.ts` (the founder-repro specs: Home, the designer opening, the patched scrollIntoView, one
workspace per new agent, the scripted designer turn) in headless Chromium. This test is its CI route.
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from serve_offline import OWNER_TOKEN
from stack import free_port

pytestmark = pytest.mark.ring3
LANE = Path(__file__).resolve().parents[1]


def test_the_config_seeds_the_token_the_offline_host_serves():
    config = (LANE / "ui" / "playwright.config.ts").read_text(encoding="utf-8")
    assert re.search(r'ownerToken = "' + re.escape(OWNER_TOKEN) + '"', config)
    assert "serve_offline.py" in config and "/api/healthz" in config and "/v1" not in config


def test_the_default_config_specs_pass_on_the_one_host():
    if not os.environ.get("AGENTOGAMI_TEST_DATABASE_URL"):
        message = "AGENTOGAMI_TEST_DATABASE_URL names no test database (it must end in _test)"
        if os.environ.get("AGENTOGAMI_REQUIRE_POSTGRES"):
            pytest.fail(message)
        pytest.skip(message)
    env = {**os.environ, "AGENTOGAMI_E2E_PYTHON": sys.executable,
           "AGENTOGAMI_E2E_API_PORT": str(free_port()), "AGENTOGAMI_E2E_UI_PORT": str(free_port())}
    run = subprocess.run([shutil.which("node"), "node_modules/@playwright/test/cli.js", "test", "--config",
                          "playwright.config.ts"], cwd=LANE / "ui", env=env, capture_output=True, timeout=300)
    output = run.stdout.decode("utf-8", errors="replace") + run.stderr.decode("utf-8", errors="replace")
    assert run.returncode == 0, output
    assert "5 passed" in output, output
