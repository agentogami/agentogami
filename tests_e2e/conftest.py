"""tests_e2e fixtures — one real assembled platform per session.

Offline by default (E2E-TEST-SYSTEM §2.2): the spawned backend is serve_offline.py — the one host (02.40: kernel,
worker, API on `/api`) for the packaged brain client, on a fresh schema of the test Postgres, with a scripted
model. Live rings gate on AGENTOGAMI_E2E_LIVE=1.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
# 05.49: the host the stack spawns imports the brain package from the checkout (clients/brain/src)
_BRAIN_SRC = str(_HERE.parent / "clients" / "brain" / "src")
if _BRAIN_SRC not in os.environ.get("PYTHONPATH", "").split(os.pathsep):
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (_BRAIN_SRC, os.environ.get("PYTHONPATH", "")) if p)

from serve_offline import OPS_TOKEN, OWNER_TOKEN  # noqa: E402
from stack import Stack, free_port, python_cmd  # noqa: E402


@pytest.fixture(autouse=True)
def _offline_database_on_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """The offline tests' database is on loopback, and they dial it with `PostgresDriver(dev=True)`; a card storing that
    address is accepted here only. Production keeps the default and refuses it (the attack test turns this off)."""
    monkeypatch.setenv("AGENTOGAMI_OFFLINE_TESTS_DIAL_LOOPBACK", "1")   # read at the call; no import here (see credential_routes)


@pytest.fixture(scope="session")
def platform():
    """(base_url, Stack) for a freshly spawned offline platform. Ephemeral
    port + temp workspaces dir + its own database schema per run — never
    touches dev data (§2.6)."""
    if not os.environ.get("AGENTOGAMI_TEST_DATABASE_URL"):
        message = "AGENTOGAMI_TEST_DATABASE_URL names no test database (it must end in _test)"
        if os.environ.get("AGENTOGAMI_REQUIRE_POSTGRES"):
            pytest.fail(message)
        pytest.skip(message)
    artifacts = _HERE / "artifacts" / time.strftime("%Y%m%d-%H%M%S")
    st = Stack(artifacts)
    port = free_port()
    st.spawn("backend", python_cmd(_HERE / "serve_offline.py"),
             env={"PORT": str(port),
                  "WORKSPACES_DIR": str(artifacts / "workspaces")})
    base = f"http://127.0.0.1:{port}"
    st.wait_http(f"{base}/api/healthz", timeout_s=60, proc_name="backend")
    yield base, st
    st.stop()


@pytest.fixture(scope="session")
def owner() -> dict[str, str]:
    """The client user's bearer header."""
    return {"Authorization": f"Bearer {OWNER_TOKEN}"}


@pytest.fixture(scope="session")
def ops() -> dict[str, str]:
    """The operator's bearer header (the same account, another user)."""
    return {"Authorization": f"Bearer {OPS_TOKEN}"}
