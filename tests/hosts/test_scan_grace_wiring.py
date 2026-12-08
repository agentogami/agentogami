"""H1-12 (review 2026-10-26): a host on the wall clock gives its runtime the scanner's skew margin (`RECOVER_GRACE_S`);
a host given one clock by its caller (tests, the reference harness) has no other clock to differ from and gets none.

The behaviour of the margin is `tests/kernel/runtime/test_runtime_clock_skew.py`; this checks `open_kernel` wires it.
"""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from test_api import api_db  # noqa: F401 - the fixture
from wiring_harness import settings_for

from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.runtime.lease import RECOVER_GRACE_S
from agentogami.testing.brain_build import fixture_client
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.conformance.composition import PlaceholderSecrets
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize("injected", [False, True], ids=["wall-clock", "one-given-clock"])
def test_open_kernel_gives_the_runtime_the_scan_grace_of_a_wall_clock_host(api_db, tmp_path, injected):  # noqa: F811
    client = fixture_client()
    settings = settings_for(api_db, tmp_path, client.root)
    clock = (lambda: datetime(2030, 1, 1, tzinfo=timezone.utc)) if injected else None

    async def go() -> timedelta:
        census = CensusTransport("anthropic", [])
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=PlaceholderSecrets()) as host:
            async with open_kernel(host, client, http_client=http, clock=clock) as kernel:
                return kernel.runtime._scan_grace

    assert run_async(go()) == (timedelta(0) if injected else timedelta(seconds=RECOVER_GRACE_S))
