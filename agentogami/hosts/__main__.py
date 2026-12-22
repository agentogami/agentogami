"""``python -m agentogami.hosts``: the host process (work items 02.40, 02.41 and 02.42; runtime-hosts.md section 2
rows and `hosts.bootstrap`; section 4 "Process model").

It loads in this order, before any database (the stage-2 integration review's C4):

1. `HostSettings` from the environment;
2. the client's files, `agent.yaml` and `deploy/<env>.yaml`, from `AGENTOGAMI_CLIENT_ROOT` (default: the working
   folder) for `AGENTOGAMI_ENV` (default `dev`), and the deploy file's `environment` checked against that name;
3. the client's folder (and its `src/`) on `sys.path`, for good, so its `tools.modules` import, then the secret
   resolver (`AGENTOGAMI_SECRET_*`, `adapters.secrets.EnvSecretResolver`; with `AGENTOGAMI_PROVIDER_KEYS`, the agent
   appliance's sealed provider keys first, `hosts/provider_keys.py`), which the skill pins' check needs;
4. the start checks (`hosts/start_checks.py:check_start`, which the appliance's model screen runs on a changed agent
   too): the deploy file's environment, the client's services, and the spec checked with `validate` (pure: a
   refused spec is exit 2 before a database is tried; `open_kernel` checks it again, since 02.01 and the tests
   enter there);
5. the host's ports, with `bootstrap` (the database is the URL variable, else the secret variable's reference,
   else the deploy file's `state.postgres_dsn`), then the kernel, with `hosts/wiring.py:open_kernel`, on the
   process's one event loop (`run_host`: the Selector loop on Windows) with the loop-stall watchdog running;
6. the API's token table, resolved (`hosts/auth.py`), and its socket, bound on `AGENTOGAMI_BIND`:`AGENTOGAMI_PORT`.
   Both come before any loop starts, so a refused token or a taken port ends the start before the worker can
   claim a run.

The worker and the scanner (02.41) run inside `serve` on this same loop (rule 1), on `kernel.runtime`: the
one runtime `open_kernel` built, which the API routes use too, since a cancel's in-process signal reaches only the
runtime whose `execute` holds the run's task. Once the kernel is built and the API's socket bound, the scanner
starts (its first pass recovers what an earlier host left), then the worker, then the API. Then it logs one ready
line, with the API's address, and waits for a stop signal (SIGINT or SIGTERM; on Windows also SIGBREAK, which a
parent sends as ``CTRL_BREAK_EVENT``). It releases everything in reverse order and exits 0: the API (the stop has
already ended its open events streams, 02.43; it stops accepting and gives the requests in flight a fixed 3 s,
`API_DRAIN_S`, so no start, cancel or resume arrives once the worker drains), then the worker (it stops
claiming, drains, gives back the leases of the runs still going and cancels them), then the scanner (its last
pass interrupts those runs), then the kernel (its relay before the engine), then the ports. A SIGTERM goes
through that stop.

A start that cannot happen exits non-zero with one line on stderr and no traceback, never a value (C12): 2 for
the configuration (the `service` extra not installed, a setting missing or refused, a client file missing, a spec
refused, a secret unavailable, a profile not built, a token refused, an address it cannot listen on), 1 for the
database (one that does not answer, one that is not migrated, or any other error it answers with, such as a role
without grants: the error's type and its SQLSTATE, nothing of the statement). The line for a database that does
not answer names where its URL came from (a variable or the deploy file), never the URL. The words of each line,
and the exit codes, are `hosts/refusals.py`'s: `agentogami inspect` (02.45) shares them.

The API (02.42 part 2) is `hosts/api.py:create_app` on the kernel, its callers' principals the token table's, served
by uvicorn's `Server` on the bound socket and on this same loop (rule 1), not by uvicorn's runner: no signal
handlers of its own (`stop_on_signals` has them), no lifespan and no access log. A host without a kernel (`serve`'s
own tests) has no API.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
from collections.abc import AsyncIterator, Callable, Mapping
import contextlib
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any

from agentogami.hosts.provider_keys import host_secrets
from agentogami.contracts import SecretRef, SecretResolver
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import ClientFiles, load_client, put_client_on_path
from agentogami.hosts.loop import run_host, start_loop_heartbeat, stop_on_signals, wait_for_stop
from agentogami.hosts.refusals import EXIT_SETTINGS, REFUSED, ListenRefused, ServiceMissing, refusal_for
from agentogami.hosts.scanner import Reconcile, Scanner, no_operations
from agentogami.hosts.settings import BIND_VAR, PORT_VAR, HostSettings, SettingsError
from agentogami.hosts.start_checks import check_start
from agentogami.hosts.wiring import KernelFactory, kernel_factory
from agentogami.hosts.worker import Worker
from agentogami.kernel.runtime import Runtime

try:  # the `service` extra (pyproject.toml): without it `main` says so in one line, not an import traceback
    import uvicorn

    from agentogami.hosts.api import create_app

    SERVICE_MISSING: str | None = None
except ImportError as missing:
    if missing.name and missing.name.partition(".")[0] not in {"fastapi", "uvicorn", "starlette"}:
        raise  # 05.49: a module of the host or of a client service that fails to import is a fault, not a missing extra
    SERVICE_MISSING = missing.name or "fastapi or uvicorn"

if TYPE_CHECKING:
    from fastapi import FastAPI

logger = logging.getLogger("agentogami.hosts")

# The API's graceful shutdown: on stop, the requests in flight get this long to finish, then uvicorn cancels them.
# Hermes's dashboard server uses the same 3 s (hermes-agent@0a374d167 hermes_cli/web_server.py:_build_uvicorn_server
# L1248-1252: a process manager escalates a SIGTERM to a SIGKILL, and uvicorn's default waits on lingering ASGI tasks
# forever). A fixed number, not `drain_s`: that setting is the worker's drain of its runs, which comes after this. The
# whole stop, at its longest: 3 s here (and up to `API_WRAP_UP_S` for a cancelled handler to end), `drain_s` 30 s for
# the runs, `worker.WRAP_UP_S` 15 s for the runs it cancels: 3 + 30 + 15 = 48 s, 53 s with the wrap-up, under the
# 60 s `stop_grace_period` the Docker phase gives the container (carried to it).
API_DRAIN_S = 3
# How long the request tasks uvicorn cancelled at the end of `API_DRAIN_S` get to end: uvicorn cancels them and
# returns without waiting. Hermes's bound on a shutdown's cancelled tasks (hermes-agent@0a374d167
# gateway/run.py:_ADAPTER_DISCONNECT_TIMEOUT_SECS_DEFAULT, L62), enough for a handler's unit to roll back.
API_WRAP_UP_S = 5.0


async def _start_loops(
    stack: AsyncExitStack, settings: HostSettings, runtime: Runtime, *, reconcile: Reconcile = no_operations,
    scanner_factory=None,
) -> Callable[[], bool]:
    """Start the scanner, then the worker, each with its stop pushed on `stack`, so they stop in reverse order.
    Returns the host's liveness check: true while both loops run (`GET /api/healthz` reads it)."""
    factory = Scanner if scanner_factory is None else scanner_factory
    scanner = factory(runtime, every_s=settings.scan_every_s, reconcile=reconcile)
    scanner.start()
    stack.push_async_callback(scanner.stop)
    worker = Worker(
        runtime, claim_limit=settings.claim_limit, claim_every_s=settings.claim_every_s,
        renew_every_s=settings.renew_every_s, drain_s=settings.drain_s,
    )
    worker.start()
    stack.push_async_callback(worker.stop)
    return lambda: scanner.alive and worker.alive


def platform_billing(built: Any, billing_factory: Any = None) -> Any:
    """The host's one billing object, attached to `built`, or `None`. Billing exists only where `AGENTOGAMI_BILLING_CONFIG` names a
    billing config. It is built by `billing_factory` (a test harness's), else by the installed host plugin that brings billing
    (`services.billing_provider`). The engine has no billing of its own: with the config set and no such plugin the host does not
    start, so a deployment that asks for billing never runs with it silently off."""
    if not os.environ.get("AGENTOGAMI_BILLING_CONFIG"):
        return None
    factory = billing_factory
    if factory is None:
        from agentogami.hosts.services import billing_provider
        factory = billing_provider()
    if factory is None:
        raise RuntimeError("AGENTOGAMI_BILLING_CONFIG is set but no installed host plugin brings billing: install the plugin, or "
                           "unset the variable to run without billing")
    billing = factory(built)
    if billing is not None:
        billing.attach()
        logger.info("billing: on, served by %s", getattr(factory, "__module__", "a test harness"))
    return billing


async def serve(
    settings: HostSettings,
    stop: asyncio.Event,
    *,
    secrets: SecretResolver | None = None,
    database_ref: SecretRef | None = None,
    kernel: KernelFactory | None = None,
    products=None,
    billing_factory: Callable[[Any], Any] | None = None,
    delivery: Any = None,
) -> None:
    """Build the host, and the kernel on it when `kernel` is given, run until `stop` is set (a signal sets it),
    then release everything.

    With a kernel, the API's token table is resolved and its socket bound, then the scanner and the worker start on
    `kernel.runtime` (02.41), then the API serves (02.42 part 2). On stop the API stops first (it admits no start,
    cancel or resume after that, and finishes the requests in flight), then the worker, then the scanner, then the
    kernel (its relay before the engine), then the ports (see the module docstring). Without one, a WARNING says
    there is no kernel, so the worker and the scanner are not running (nor is the API). The stops run while the stop
    signals are still handled, so a second signal does not cut a drain short. The watchdog is cancelled before the
    kernel and the ports are released, and the ready line comes once the stop signals are handled and the loops and
    the API run, so a signal sent after it is a graceful stop.
    `products` explicitly shares the retained workspace/vault services with the
    brain destination; callers omitting it retain serve's configured startup.
    `billing_factory` is a test harness's own construction of the platform billing, called with the built kernel instead of
    the installed billing provider (`platform_billing`; so the e2e backend can hand the library its in-memory Stripe). It is a Python argument only, never an
    environment value or a file, and the entry point `python -m agentogami.hosts` never passes it; billing still exists only where
    `AGENTOGAMI_BILLING_CONFIG` names a billing.yaml.
    `delivery` is the integration surfaces to serve in place of the client's delivery file (`hosts/delivery.py`); only
    `agentogami dev` passes it (`hosts/dev.py`: the API docs on), and `None`, the default, reads the client's file as before.
    """
    # Pattern from hermes-agent@0a374d167 gateway/run_shutdown.py:GatewayShutdownMixin._stop_impl (L2228-2264: drain
    # the active work, interrupt what is left, then finalize the agents and adapters, then release the runtime state,
    # then close the session databases) (L38-134: the pollers
    # start after the startup writes; on the way out the server "has stopped taking requests" (L119-134), then the
    # background runs drain, then the services stop), with changes: each stop is registered on an exit stack the
    # moment its part is built, so the release is the reverse of the build, a failed start included; the API's
    # token table and socket come before the loops, and its serving after them.
    if kernel is not None and SERVICE_MISSING is not None:
        raise ServiceMissing(f"{SERVICE_MISSING} is not installed: install agentogami[service] (the host's API)")
    billing = None
    async with bootstrap(settings, secrets=secrets, database_ref=database_ref) as host, AsyncExitStack() as stack:
        built = None if kernel is None else await stack.enter_async_context(kernel(host))
        if built is not None:
            # Today's day limit follows the build this host was started on, before any run is claimed (hosts/day_limit.py)
            from agentogami.hosts.day_limit import follow_started_build
            await follow_started_build(built)
        if built is not None:  # a refused token or a taken port ends the start here, before any loop claims a run
            # The host's `stop` ends the open events streams (02.43): it is set before `_api` starts uvicorn's
            # shutdown, so no stream waits out the drain.
            from agentogami.hosts.services import brings_product_layer
            authenticator = await authenticator_for(built)
            if products is None:
                products = getattr(built, "_products", None)
                if products is None and brings_product_layer(getattr(built, "client", None)):  # 05.49, A1-01: the client's service
                    from agentogami.hosts.product import open_product_services
                    products = await asyncio.to_thread(open_product_services, built)
            if products is not None:   # Studio's host: a provider key still on the compose file's placeholder is named once, here
                from agentogami.hosts.admin_keys import note_placeholder_keys
                await note_placeholder_keys(built)
            billing = platform_billing(built, billing_factory)
            if getattr(built, "knowledge", None) is not None:   # Issue #80, the AI summary of each uploaded document, on this host's billing
                from agentogami.hosts.knowledge_summary import port_for
                built.knowledge.summary = port_for(built, billing)
            app = create_app(built, authenticator, stop=stop, products=products,
                             knowledge=getattr(built, "knowledge", None), billing=billing,
                             **({} if delivery is None else {"delivery": delivery}))
            sock = stack.enter_context(_listen(settings))
        stop_watchdog = start_loop_heartbeat(settings.loop_stall_warn_s)
        try:
            with stop_on_signals(stop):
                async with AsyncExitStack() as loops:
                    ready = "agentogami host ready: client %s, artifacts in %s"
                    details = [host.settings.client_id, host.settings.artifacts_dir]
                    if built is None:
                        logger.warning("no kernel: the worker and the scanner are not running")
                    else:
                        app.state.loops_alive = await _start_loops(loops, settings, built.runtime,
                            reconcile=built.recovery.reconcile_admitted,
                            **({} if getattr(built, "act_requirements", None) is None else
                               {"scanner_factory": built.act_requirements.scanner}))
                        if billing is not None:   # The sweep (every 5 minutes) and the nightly reconcile, stopped with the host
                            sweeping = asyncio.get_running_loop().create_task(billing.run(stop))
                            async def stop_billing() -> None:
                                sweeping.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await sweeping
                                await billing.close()   # the charges in flight (bounded), before the kernel closes
                            loops.push_async_callback(stop_billing)
                        agent_usage = getattr(app.state, "agent_usage", None)
                        if agent_usage is not None:   # The live agents' usage pull (every 60 s), stopped with the host
                            pulling = asyncio.get_running_loop().create_task(agent_usage.run(stop))
                            async def stop_pulling() -> None:
                                pulling.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await pulling
                                await agent_usage.close()
                            loops.push_async_callback(stop_pulling)
                        visitor_files = getattr(app.state, "visitor_files", None)
                        if visitor_files is not None:   # A live agent's visitors' files past their time (every 10 minutes)
                            sweeping_files = asyncio.get_running_loop().create_task(visitor_files.run(stop))
                            async def stop_sweeping_files() -> None:
                                sweeping_files.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await sweeping_files
                            loops.push_async_callback(stop_sweeping_files)
                        await _sweep_agent_copies(built, products, authenticator)
                        ocr = _ocr_worker(built)
                        if ocr is None:
                            await _note_ocr_off(built)
                        if ocr is not None:   # The knowledge OCR worker (one document at a time), stopped with the host
                            reading = asyncio.get_running_loop().create_task(ocr.run(stop))
                            async def stop_reading() -> None:
                                reading.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await reading
                                await ocr.close()
                            loops.push_async_callback(stop_reading)
                        mcp = getattr(app.state, "mcp", None)
                        if mcp is not None:   # phase 2: the MCP SDK's session manager lives while the API serves (hosts/delivery_mcp.py)
                            await loops.enter_async_context(mcp.run())
                        address = await loops.enter_async_context(_api(app, sock))  # stops first
                        ready, details = ready + ", API on %s", [*details, address]
                    logger.info(ready, *details)
                    await wait_for_stop(stop)
        finally:
            stop_watchdog()
            gateway = None if built is None else getattr(app.state, "agent_gateway", None)
            if gateway is not None:    # The last developer-key counts are written before the database closes
                await gateway.close()


async def _sweep_agent_copies(kernel, products, authenticator) -> None:
    """Issue #111 / (spec copy-agent section 2): finish copies committed before a restart and clear stale staging. Failure is logged, never fatal."""
    if products is None or not getattr(kernel, "composer", None):
        return
    from agentogami.hosts.agent_copy_routes import sweep_copies
    try:
        summary = await sweep_copies(kernel, products, authenticator)
    except Exception:
        logger.exception("agent copy sweep failed; retrying at the next start")
        return
    if any(summary.values()):
        logger.info("agent copy sweep: %s", summary)


def _ocr_worker(built: Any) -> Any:
    """The knowledge OCR worker of a host whose spec ingests knowledge, when AGENTOGAMI_OCR_URL names the OCR service; else
    None (the jobs wait, pending with the reason `ocr-off`). A malformed address is one WARNING, and no worker."""
    if getattr(built, "knowledge", None) is None:
        return None
    from agentogami.hosts.knowledge_ocr import ocr_url, ocr_worker_for
    try:
        url = ocr_url(os.environ)
    except ValueError as error:
        logger.warning("knowledge OCR is off: %s", error)
        return None
    if url is None:
        return None
    logger.info("knowledge OCR on: %s", url)
    return ocr_worker_for(built, url)


async def _note_ocr_off(built: Any) -> None:
    """Review I3: a knowledge host with no OCR service says so on the jobs that wait. A failure is one WARNING, never a failed start."""
    if getattr(built, "knowledge", None) is None:
        return
    from agentogami.capabilities.knowledge.store import KnowledgeStore
    from agentogami.hosts.knowledge_ocr import note_ocr_off
    try:
        await note_ocr_off(KnowledgeStore(built.host.engine), built.host.settings.client_id)
    except Exception as error:  # noqa: BLE001 - only a card's sentence depends on it
        logger.warning("knowledge OCR is off, and the waiting jobs could not be marked: %s", type(error).__name__)


def _listen(settings: HostSettings) -> socket.socket:
    """A socket listening on `settings.bind`:`settings.port`, or `ListenRefused` (one line naming the address, both
    variables and the system's reason). Pattern from uvicorn's `Config.bind_socket` (config.py L592-606), with
    `socket.create_server`: a port in use is our one-line refusal and not uvicorn's `sys.exit(3)`."""
    family = socket.AF_INET6 if ":" in settings.bind else socket.AF_INET
    try:
        return socket.create_server((settings.bind, settings.port), family=family)
    except OSError as error:
        raise ListenRefused(
            f"cannot listen on {settings.bind}:{settings.port} ({error.strerror or type(error).__name__}): set "
            f"{PORT_VAR} to a free port, or {BIND_VAR} to an address of this machine"
        ) from None


# Pattern from hermes-agent@0a374d167 hermes_cli/web_server.py:_build_uvicorn_server (L1191-1254: uvicorn's
# `Server` built from a `Config`, `log_level="warning"`, `timeout_graceful_shutdown=3` at L1252) and its `_serve`
# (L1609-1636: `config.load()`, the lifespan set, `startup()`, `main_loop()`, `shutdown()` driven by the caller on its
# own loop), with changes: the socket is bound by the caller (`_listen`); no lifespan, no signal handlers (the host's
# `stop_on_signals` has them) and no access log.
@asynccontextmanager
async def _api(app: FastAPI, sock: socket.socket) -> AsyncIterator[str]:
    """Serve `app` on `sock`, on this loop, and yield its URL (with the port the OS gave, for port 0). On exit: stop
    accepting, let the requests in flight finish (up to `API_DRAIN_S`; then they are cancelled, and get up to
    `API_WRAP_UP_S` to end), and close the connections, before the caller stops the worker and releases the kernel."""
    config = uvicorn.Config(
        app, lifespan="off", log_config=None, log_level="warning", access_log=False, proxy_headers=False,
        timeout_graceful_shutdown=API_DRAIN_S,
    )
    config.load()
    server = uvicorn.Server(config)
    server.lifespan = config.lifespan_class(config)
    await server.startup(sockets=[sock])
    serving = asyncio.get_running_loop().create_task(server.main_loop())
    host, port = sock.getsockname()[:2]
    try:
        yield f"http://{f'[{host}]' if sock.family == socket.AF_INET6 else host}:{port}"
    finally:
        server.should_exit = True
        await serving
        await server.shutdown(sockets=[sock])
        # Pattern from hermes-agent@0a374d167 gateway/run_adapters.py:_cancel_secondary_profile_reconnect_tasks
        # (L902-910: the tasks cancelled, then `asyncio.wait(tasks, timeout=...)` and a warning for the unfinished),
        # with changes: uvicorn cancelled them; the wait is for a handler that outlives its cancel, so it never
        # writes after the worker drains or the kernel closes.
        cancelled = set(server.server_state.tasks)  # a task leaves the set when it ends
        if cancelled:
            _done, unfinished = await asyncio.wait(cancelled, timeout=API_WRAP_UP_S)
            if unfinished:
                logger.warning("API stopped with %d request task(s) still ending", len(unfinished))


async def _run(settings: HostSettings, client: ClientFiles, secrets: SecretResolver, *, _task_sandbox=None,
               _code_sandbox=None, delivery: Any = None) -> None:
    from agentogami.hosts.services import brings_product_layer, host_client_deps
    if _code_sandbox is not None:
        # S1 / (manager item 6): this host's sidecars left by an earlier process that died are removed at start.
        await _code_sandbox.reap_orphans()
    products = None
    if brings_product_layer(client):  # 05.49, A1-01: the product layer is the service of the client whose entry asks for it
        from agentogami.hosts.product import open_product_services
        products = await asyncio.to_thread(open_product_services, client)
    client_deps = await host_client_deps(settings, client, secrets, products=products)
    await serve(
        settings, asyncio.Event(), secrets=secrets, database_ref=client.deploy.state.postgres_dsn,
        kernel=kernel_factory(client, client_deps=client_deps, products=products, _task_sandbox=_task_sandbox,
                              _code_sandbox=_code_sandbox),
        products=products, delivery=delivery,
    )


def main(environ: Mapping[str, str] | None = None) -> int:
    """Run the host until it is told to stop and return the process's exit code.

    Each refusal is one line that names what to fix and never a value (the module docstring)."""
    # Pattern from hermes-agent@0a374d167 gateway/run.py:GatewayRunner.__init__ (L3472-3511: the configuration
    # is read once, before anything is built), with changes: each read that can fail is a one-line refusal here.
    if SERVICE_MISSING is not None:  # the host always serves its API: nothing to start without the extra
        why = f"{SERVICE_MISSING} is not installed: install agentogami[service] (the host's API)"
        return _refused(why, EXIT_SETTINGS)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings: HostSettings | None = None
    try:
        settings = HostSettings.from_env(environ)
        client = load_client(settings.client_root, settings.env)
        put_client_on_path(client.root)  # `validate` imports the spec's tool modules
        # The environment's AGENTOGAMI_SECRET_* variables, and the agent appliance's sealed provider keys first when it
        # has them (hosts/provider_keys.py, Docker feature step 4).
        secrets = host_secrets(os.environ if environ is None else environ)
        sandbox = check_start(settings, client, environ, secrets)  # the model screen checks a change with it too
        from agentogami.hosts.code_sandbox import configured_code_sandbox
        code_sandbox = configured_code_sandbox(environ)
        run_host(_run(settings, client, secrets, **({} if sandbox is None else {'_task_sandbox':sandbox}),
                      **({} if code_sandbox is None else {'_code_sandbox': code_sandbox})))
        from agentogami.hosts.model_portal import EXIT_RESTART, restart_requested
        if restart_requested():  # the model screen changed a role: the supervisor starts the host on the new settings
            return EXIT_RESTART
    except REFUSED as error:  # one line each, in `refusals.py`: the CLI's `agentogami inspect` says the same
        refusal = refusal_for(error, settings)
        return _refused(refusal.why, refusal.code)
    return 0


def _refused(why: str, code: int) -> int:
    print(f"agentogami: cannot start: {why}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
