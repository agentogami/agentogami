"""03.10's two bounded process barriers around real runtime resume and claim.

Ported from hermes-agent@0a374d167 tests/conformance/persistence/
test_cell2_consume_once.py:CLAIMANT (25-44), with changes: use the host's kernel
on Postgres. Exit 0 means a claimed run was executed; 10 is a clean lost claim.
Exceptions/timeouts remain errors, and neither code substitutes for an effect.
"""

import asyncio
import json
import os
from datetime import datetime
from pathlib import Path

import httpx

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.settings import HostSettings
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import make_engine
from agentogami.testing.db import run_async
from agentogami.testing.reference.act import act_client, refund_version
from agentogami.testing.reference.harness import (
    BARRIER_VAR, CLOCK_VAR, EFFECTS_VAR, SCRIPTS_VAR, HarnessClock, ReferenceRouter,
)
from agentogami.testing.reference.client.orders import ORDER_DESK
from agentogami.testing.reference.desk import ReferenceDesk

SCRIPT = "from agentogami.testing.reference.binding_worker import main\nmain()\n"


async def _released(path):
    end = asyncio.get_running_loop().time() + 55  # Hermes CLAIMANT's bound.
    while not path.exists():
        if asyncio.get_running_loop().time() >= end:
            raise AssertionError("B2 worker release barrier never reached")
        await asyncio.sleep(0.005)


async def _run():
    settings = HostSettings.from_env()
    client = act_client(load_client(settings.client_root, settings.env))
    clock = HarnessClock(datetime.fromisoformat(os.environ[CLOCK_VAR]))
    scripts = {key: tuple((name, args) for name, args in value)
               for key, value in json.loads(os.environ[SCRIPTS_VAR]).items()}
    engine = make_engine(settings.database_url, pooled=False)
    desk = ReferenceDesk(Path(os.environ[EFFECTS_VAR]))
    desk.engine = engine
    token = ORDER_DESK.set(desk)
    barrier = Path(os.environ[BARRIER_VAR])
    run_id = os.environ["AGENTOGAMI_REFERENCE_RUN"]
    actor = Principal(client_id=settings.client_id, tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER,
                      scopes=frozenset({"orders.read", "orders.write"}))
    try:
        async with bootstrap(settings, secrets=EnvSecretResolver(os.environ)) as host:
            async with httpx.AsyncClient(transport=ReferenceRouter(engine, scripts, {})) as http:
                with refund_version("1"):
                    async with open_kernel(host, client, http_client=http, clock=clock) as kernel:
                        barrier.with_suffix(".ready").touch()
                        await _released(Path(os.environ["AGENTOGAMI_REFERENCE_RESUME_GO"]))
                        await kernel.runtime.resume(run_id, actor)
                        barrier.with_suffix(".resumed").touch()
                        await _released(Path(os.environ["AGENTOGAMI_REFERENCE_CLAIM_GO"]))
                        leases = await kernel.runtime.claim(f"b2-{os.getpid()}", 1)
                        assert all(lease.run_id == run_id for lease in leases)
                        for lease in leases:
                            await kernel.runtime.execute(lease)
                        barrier.with_suffix(".result").write_text(json.dumps({
                            "pid": os.getpid(), "claimed": len(leases),
                            "generations": [lease.generation for lease in leases],
                        }), encoding="utf-8")
                        return 0 if leases else 10
    finally:
        ORDER_DESK.reset(token)
        await engine.dispose()


def main():
    raise SystemExit(run_async(_run()))
