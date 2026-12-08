"""The worker host the reference kernel kills (work item 02.01 part 1; runtime-hosts.md section 6 A6; design section
13.2 L1369): what `python -m agentogami.hosts`'s `main` runs (the settings and the client's files from the
environment, the client's folder on `sys.path`, then `serve` under `run_host`, whose worker and scanner run on the
kernel's runtime), with the two swaps of 02.41's kill test (`tests/hosts/test_worker_scanner.py:CHILD`) in the
kernel factory: the model is the reference kernel's census router (`harness.ReferenceRouter`, the runs' scripts from
`AGENTOGAMI_REFERENCE_SCRIPTS`) and the clock the harness's, stopped at `AGENTOGAMI_REFERENCE_CLOCK`.

`lookup_order`'s desk (`desk.ReferenceDesk`) parks at `AGENTOGAMI_REFERENCE_BARRIER` before it records the read's
effect in `AGENTOGAMI_REFERENCE_EFFECTS`: the worker is killed there, after the frontier's commit. The process logs
WARNING and above only: 00.8's `spawn_child` pipes its output, so it stays quiet.

`ReferenceKernel.kill_worker` runs it as `from agentogami.testing.reference.worker_host import main; main()`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime
from pathlib import Path

import httpx

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.hosts.__main__ import serve
from agentogami.hosts.client import ClientFiles, load_client, put_client_on_path
from agentogami.hosts.loop import run_host
from agentogami.hosts.settings import HostSettings
from agentogami.hosts.wiring import kernel_factory
from agentogami.kernel.state import make_engine
from agentogami.testing.reference.client.orders import ORDER_DESK
from agentogami.testing.reference.desk import ReferenceDesk
from agentogami.testing.reference.harness import (
    BARRIER_VAR,
    CLOCK_VAR,
    EFFECTS_VAR,
    SCRIPTS_VAR,
    READ_VAR,
    FIXTURES_VAR,
    HarnessClock,
    ReferenceRouter,
    RunScript,
    observe_read,
)


@contextmanager
def fixture_catalog(client: ClientFiles) -> Iterator[None]:
    """Recheck explicitly transported owned fixture provenance in this interpreter.

    Ordinary workers keep their original catalog. A fixture override lasts only
    for this host, and cannot load paths outside the existing reviewed fixtures.
    """
    raw = os.environ.get(FIXTURES_VAR)
    if not raw:
        yield
        return
    from agentogami.hosts import wiring
    from agentogami.testing.fakes.capability_catalog import reviewed_fixture_entries

    try:
        entries = json.loads(raw)
    except (TypeError, ValueError):
        raise AssertionError("invalid reviewed worker fixture provenance") from None
    assert isinstance(entries, dict) and set(entries) == set(client.spec.capabilities), (
        "reviewed worker fixture entries differ from the selected client's enabled capabilities"
    )
    reviewed = reviewed_fixture_entries(entries, client.spec.capabilities)
    original = wiring.CATALOG
    wiring.CATALOG = {**original, **reviewed}
    try:
        yield
    finally:
        wiring.CATALOG = original


async def _host(scripts: dict[str, RunScript], clock: HarnessClock) -> None:
    settings = HostSettings.from_env()
    client = load_client(settings.client_root, settings.env)
    from agentogami.testing.reference.act import PROFILE_VAR, REVOKED_VAR, act_client
    if os.environ.get(PROFILE_VAR) == "act":
        client = act_client(client, revoked=os.environ.get(REVOKED_VAR))
    put_client_on_path(client.root)
    assert settings.database_url is not None
    from agentogami.testing.conformance.host_services import trusted_task_sandbox
    # 05.49: a profile that requires an execution backend (the operator profile) gets the trusted sandbox the real host
    # reads from its pinned operator file (`kernel_factory(_task_sandbox=...)`); here the suite's fixture one, never launched.
    with fixture_catalog(client), trusted_task_sandbox(client) as sandbox:
        router_engine = make_engine(settings.database_url, pooled=False)  # the router's own reads (attempt -> run)
        if os.environ.get(PROFILE_VAR) == "act":
            ORDER_DESK.get().engine = router_engine
        try:
            router = ReferenceRouter(router_engine, scripts, {})
            async with httpx.AsyncClient(transport=router) as http_client:
                factory = kernel_factory(client, http_client=http_client, clock=clock, _task_sandbox=sandbox)

                @asynccontextmanager
                async def observed_factory(host):
                    async with factory(host) as kernel:
                        if os.environ.get(PROFILE_VAR) == "act":
                            claim = kernel.runtime.claim
                            async def observed_claim(*args, **kwargs):
                                leases = await claim(*args, **kwargs)
                                ready = Path(os.environ[BARRIER_VAR] + ".ready")
                                if not ready.exists():
                                    ready.write_text(json.dumps([lease.run_id for lease in leases]), encoding="utf-8")
                                return leases
                            kernel.runtime.claim = observed_claim
                            if os.environ.get("AGENTOGAMI_REFERENCE_PROGRESS_CRASH") == "after_checkpoint":
                                from sqlalchemy import select
                                from agentogami.kernel.state import tables
                                from agentogami.testing.faults import park
                                # The owned act fixture runs the default spec. The
                                # host facade delegates reads, but assigning a
                                # method there does not change Runtime.execute's
                                # self._checkpoint on the underlying runtime.
                                runtime = kernel._spec_routes.default
                                checkpoint = runtime._checkpoint
                                async def observed_checkpoint(*args, **kwargs):
                                    result = await checkpoint(*args, **kwargs)
                                    async with router_engine.connect() as conn:
                                        succeeded = (await conn.execute(select(tables.operations.c.op_id).where(
                                            tables.operations.c.status == "succeeded",
                                            tables.operations.c.reason == "no_progress",
                                            tables.operations.c.client_id == settings.client_id))).first()
                                    if succeeded:
                                        park(os.environ[BARRIER_VAR] + ".progress")
                                    return result
                                runtime._checkpoint = observed_checkpoint
                        from agentogami.testing.reference.fixture_context import fixture_execution
                        with fixture_execution(kernel.runtime):
                            yield kernel
                await serve(
                    settings, asyncio.Event(), secrets=EnvSecretResolver(os.environ),
                    database_ref=client.deploy.state.postgres_dsn,
                    kernel=observed_factory,
                )
        finally:
            await router_engine.dispose()


def main() -> None:
    """Serve the reference kernel until the harness kills this process (see the module docstring)."""
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    scripts = {
        run_id: tuple((str(name), dict(args)) for name, args in calls)
        for run_id, calls in json.loads(os.environ[SCRIPTS_VAR]).items()
    }
    clock = HarnessClock(datetime.fromisoformat(os.environ[CLOCK_VAR]))
    selected = os.environ.get(READ_VAR)
    act = os.environ.get("AGENTOGAMI_REFERENCE_PROFILE") == "act"
    desk = ReferenceDesk(Path(os.environ[EFFECTS_VAR]), barrier=None if act else Path(os.environ[BARRIER_VAR]))
    if os.environ.get("AGENTOGAMI_REFERENCE_PROGRESS_CRASH") == "after_admission":
        from agentogami.kernel.dispatch.admission import Admission
        from agentogami.testing.faults import park
        transaction = Admission._transaction
        async def observed_admission(service, *args, **kwargs):
            result = await transaction(service, *args, **kwargs)
            if result.operation.reason == "no_progress":
                park(os.environ[BARRIER_VAR] + ".progress")
            return result
        Admission._transaction = observed_admission
    if not selected or act:
        ORDER_DESK.set(desk)
    from agentogami.testing.reference.act import VERSION_VAR, refund_version
    with refund_version(os.environ.get(VERSION_VAR, "1")), observe_read(
            selected, Path(os.environ[EFFECTS_VAR]), barrier=Path(os.environ[BARRIER_VAR])):
        run_host(_host(scripts, clock))
