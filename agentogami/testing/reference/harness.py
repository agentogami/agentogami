"""The reference kernel's harness (work item 02.01 part 1; spec 02 README row 02.01; runtime-hosts.md section 6 A6;
design section 13.2 L1365 (A2), L1369 (A6)).

`ReferenceKernel` is what `agentogami.testing.red_board.reference_kernel(schema)` returns: the reference composition
(`client/`: the `assist` agent `reference-orders` and its one READ tool, `lookup_order`) on the real kernel, built
the way a host builds it, and driven synchronously for the red board's cases. Each step is one `run_async` call
(rule 5) that enters, on a loop of its own:

1. `bootstrap(settings, secrets=...)`, the host's ports on the harness's store, with a resolver over the
   composition's one fake provider key;
2. `open_kernel(host, load_client(CLIENT_ROOT, "dev"), http_client=..., clock=...)`, the host's own kernel wiring
   (`hosts/wiring.py`), whose HTTP client sends every model request to the census transport (`ReferenceRouter`)
   and whose clock is the harness's (`HarnessClock`);
3. the step itself, on the `Kernel` record: `kernel.runtime`, a `Worker` or a `Scanner` on it, as `serve` runs them.

The model is the only fake. The store, compose, the gateway, dispatch, the budget, the outbox relay, the worker and
the scanner are the kernel's own.

**The model** is the census transport (`agentogami.testing.census.CensusTransport`), one per run: `ReferenceRouter`
reads each request's attempt ID (`ATTEMPT_HEADER`), finds the run whose reservation it is, and hands the request to
that run's transport, made on the run's first request in this process from the run's script (`start(script=...)`;
by default, one `lookup_order` call per order ID the input names, `o-<n>`), each call a turn of its own, then the
answer `FINAL_ANSWER`. A run that resumes in this process after a killed worker sent its first requests picks up its
script where the reservations say the run is (Hermes's `Director` scripts each worker attempt the same way).

**The store.** `pg_schema` is one schema per test session, shared by every case and left unmigrated (a case of
`tests/hosts/` reads it unmigrated). So each process makes one sibling schema of its own in the test database
(`isolated_schema`, the `migrated_runtime_db` way), migrates it to head once, and drops it at exit; each harness
isolates its runs there by a **fresh client ID** (`ref-<hex>`): the worker claims, the scanner recovers, the relay
exports and the census reads only that client's rows.

**The clock** is stopped (`HarnessClock`, as runtime's tests and 02.41's kill test run): the leases, the deadline,
the budget's days and dispatch's time left all read it, and only `scan` moves it, past the lease (`LEASE_S` + 1 s),
so a pass recovers a dead worker's run only once its lease has run out on this clock. A worker the harness kills
runs on the same instant (`kill_worker` passes it on).

**The steps:** the original run/crash/census methods plus real transport, context, limits, lifecycle and authority
scenarios for A1-A7/I13 (02.01b). Optional `client` and `catalog` select a client composition; scenario capabilities
are added through that catalog. `crash_log` records `kill_worker`, `scan` and `resume` (runtime-hosts section 8).
Spec 03's unbuilt act profile is refused by `reference_kernel` before construction.

**The seam** of A2 (02.76's `building_with`, the precedent): while a step runs, compose's `build_engine` is wrapped
(`agentogami.kernel.compose.composer.build_engine`, put back after) to hand dispatch the harness's `ToolCensus` as its
observer (a `Composer(observer=...)` takes it; `open_kernel` passes none), to add the `extra_tools` toolset and to
keep each engine built, for `call_tool_without_token`. Nothing else of the agent changes.

Pattern from hermes-agent@0a374d167 tests/e2e/core/kanban/test_kanban_worker_sigkill.py:_drive (L104-132: a real
worker parks on its provider call, it is SIGKILLed, the claim expires, the reclaim runs, the retry completes once)
and test_sigkilled_worker_is_reclaimed_and_the_retry_completes_once (L152-168), and `Director` (L64-89: the fake
model scripted per worker attempt, by the request it is sent), with changes: the worker is the host's own (`serve`
with the `kernel=` seam, 02.41's `CHILD`), the kill point is the read's handler after the frontier's commit
(`desk.ReferenceDesk`), the store is Postgres and the reclaim is `recover` then an explicit `resume`; and
agentogami tests/kernel/runtime/execute_harness.py:Rig (its ideas: a stopped clock, the census transport, one run
driven to its end in-process), built here on `open_kernel` instead of by hand.
"""

from __future__ import annotations

import asyncio
import atexit
import functools
import json
import hashlib
import os
import re
import shutil
import sys
import tempfile
import time
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

import httpx
from pydantic_ai import Agent, RunContext, Tool
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset
from pydantic_ai.usage import RunUsage
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

import agentogami.kernel.compose.composer as composer_module
import agentogami.hosts.wiring as wiring_module
from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.api import AuthorizedAction, ToolContext, ToolOutcome, tool
from agentogami.contracts import (
    TERMINAL_RUN_STATUSES,
    AgentSpec,
    BudgetScopeKind,
    Principal,
    PrincipalKind,
    ReadAudit,
    RunResult,
    RunStatus,
    Scope,
    SecretRef,
    SecretResolver,
)
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import ClientFiles, load_client
from agentogami.kernel.compose import DeploySpec
from agentogami.hosts.scanner import Scanner, ScanPass
from agentogami.hosts.settings import HostSettings
from agentogami.hosts.wiring import Kernel, open_kernel
from agentogami.hosts.worker import Worker
from agentogami.kernel.budget import MODEL_PURPOSES, RUN_PERIOD
from agentogami.kernel.compose.engine import build_engine
from agentogami.kernel.compose.skill_pins import skill_tree_pin
from agentogami.kernel.dispatch import GuardToolset, KernelToolCapability, sdk_tool
from agentogami.kernel.events.registry import EventType
from agentogami.kernel.gateway import ATTEMPT_HEADER
from agentogami.kernel.runtime import OPERATOR_SCOPE, RunInspection
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.census import (
    CensusTransport,
    ModelCensus,
    Reply,
    Text,
    ToolCall,
    ToolCensus,
    ToolCensusView,
    model_census,
    tool_census,
)
from agentogami.testing.db import PgSchema, isolated_schema, run_async
from agentogami.testing.faults.harness import PACKAGE_ROOT, kill_and_reap, kill_at_barrier, spawn_child, wait_for
from agentogami.testing.red_board import NotBuilt
from agentogami.testing.reference.client.orders import LOOKUP, ORDER_DESK
from agentogami.testing.reference.desk import ReferenceDesk, count_effects
from agentogami.testing.reference.unclassified import UNKNOWN, UNKNOWN_SPEC

__all__ = [
    "CLIENT_ROOT", "KILL_POINT", "CommittedAudit", "FrontierRecord", "HarnessClock", "ReferenceInspection",
    "ReferenceKernel", "ReferenceRouter", "ScanPasses", "StartedRun",
]

T = TypeVar("T")

CLIENT_ROOT = Path(__file__).resolve().parent / "client"
ENV = "dev"
FAKE_KEY = "sk-fake-reference-key-0123456789abcdef"  # a literal fake, never a real credential
KEY_VARIABLE = variable_for(SecretRef(secret="reference/dev/anthropic"))  # deploy/dev.yaml's provider key
TENANT = "t1"
SUBJECT = "u1"
READ_SCOPES = frozenset({"orders.read"})  # lookup_order's (client/orders.py)
FINAL_ANSWER = "Done."
ORDER_ID = re.compile(r"\bo-\d+\b")
KILL_POINT = "after_frontier_commit"
NO_TOOLSPEC = "no_toolspec"
EXTRA_TOOLS = frozenset({NO_TOOLSPEC, UNKNOWN})
LEASE_S = HostSettings.lease_s  # the host's default lease, which the harness's settings keep
RUN_WAIT_S = 60.0  # a run that never ends fails its step instead of hanging the case
POLL_S = 0.02
WORKER_CLAIM_EVERY_S = 0.05
AUDITED = EventType.TOOL_AUDITED.value

# What the killed worker host reads (worker_host.py), besides the host's own AGENTOGAMI_* settings.
SCRIPTS_VAR = "AGENTOGAMI_REFERENCE_SCRIPTS"
EFFECTS_VAR = "AGENTOGAMI_REFERENCE_EFFECTS"
BARRIER_VAR = "AGENTOGAMI_REFERENCE_BARRIER"
CLOCK_VAR = "AGENTOGAMI_REFERENCE_CLOCK"
READ_VAR = "AGENTOGAMI_REFERENCE_READ"
FIXTURES_VAR = "AGENTOGAMI_REFERENCE_CAPABILITY_FIXTURES"
WORKER_SCRIPT = "from agentogami.testing.reference.worker_host import main\nmain()\n"


def _restart_phases(payload: bytes) -> tuple[str, ...]:
    """Fixed diagnostic grammar only; incomplete/oversized fields never become output.

    Reuse faults.harness.kill_at_barrier's bounded whitelisted-marker pattern.
    OBSERVED: its 4000-byte/8-record caps bound diagnostics, not worker deadlines.
    """
    records = re.findall(
        rb"(?m)^(REFERENCE restart phase=(?:startup|imports_complete|host_ready_claim|read_enter)"
        rb" elapsed=(?:0|[1-9][0-9]{0,11})\.[0-9]{6} pid=[1-9][0-9]{0,19})\r?\n",
        payload[-4000:],
    )[-8:]
    return tuple(record.decode('ascii') for record in records)


RunScript = tuple[tuple[str, dict[str, Any]], ...]  # a run's tool calls, in the order the model makes them


@contextmanager
def observe_read(name: str | None, effects: Path, *, census: ToolCensus | None = None,
                 barrier: Path | None = None) -> Iterator[None]:
    """Observe and delegate the selected real READ, preserving its schema and body.

    Reuses 04.04's reader wrapper and 02.04 J2's barrier before the actual body.
    A completed-body journal is independent of dispatch's token observer.
    """
    from agentogami.kernel.dispatch import authorized_action
    from agentogami.testing.faults import park
    from agentogami.testing.reference.desk import _journal

    if name is None:
        yield
        return

    def wrap(made: Tool[Any]) -> Tool[Any]:
        if made.name != name:
            return made
        body = made.function

        @functools.wraps(body)
        async def observed(ctx: RunContext[Any], /, **args: Any) -> Any:
            if barrier is not None:
                park(barrier)
            action = authorized_action()
            if census is not None:
                census.ran(name, action)
            result = await body(ctx, **args)
            run_id, tool_call_id = action.prepared.call_key
            _journal(effects, {"pid": os.getpid(), "run_id": run_id, "tool_call_id": tool_call_id, "tool": name})
            return result

        made.function = observed
        made.function_schema = replace(made.function_schema, function=observed)
        return made

    original_sdk = composer_module.sdk_tool

    def native(*args: Any, **kwargs: Any) -> Tool[Any]:
        return wrap(original_sdk(*args, **kwargs))

    # Observe before dispatch captures original function/scheduling authority.
    composer_module.sdk_tool = native
    try:
        yield
    finally:
        composer_module.sdk_tool = original_sdk


# --------------------------------------------------------------------------------------------
# What the steps return
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class StartedRun:
    """A run `start` admitted."""

    run_id: str


@dataclass(frozen=True)
class ReferenceInspection:
    """`Runtime.inspect`'s record, with the run's status at the top, as the cases read it."""

    inspection: RunInspection

    @property
    def status(self) -> RunStatus:
        return self.inspection.run.status


@dataclass(frozen=True)
class FrontierRecord:
    """What the store holds of a run's frontier (design section 8.6 L1): whether a model response with tool
    calls is stored (`messages` and its `message_tool_calls`), and the tool calls counted on the run's budget row."""

    response_persisted: bool
    tool_calls_counted: int


@dataclass(frozen=True)
class CommittedAudit:
    """A read's `tool.audited` event (02.71), and when it had committed, on the database's clock: the first time a
    connection of the harness saw the row (`committed_at`), at a request's stamp or at this read. PostgreSQL keeps no
    commit time (`track_commit_timestamp` is off), so this is an upper bound: the event committed no later."""

    event_id: str
    run_id: str
    audit: ReadAudit
    committed_at: datetime


@dataclass(frozen=True)
class ScanPasses:
    """`scan`'s two passes: one while the dead worker's lease is live, one once it has run out."""

    live: ScanPass
    expired: ScanPass


class HarnessClock:
    """A stopped clock (runtime's tests' `Clock`): `now` until `advance` moves it."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


# --------------------------------------------------------------------------------------------
# The model: one census transport per run
# --------------------------------------------------------------------------------------------


def replies_for(script: RunScript) -> list[Reply]:
    """The model's turns for a run: each scripted call a turn of its own, then the answer."""
    return [*(ToolCall(name, dict(args)) for name, args in script), Text(FINAL_ANSWER)]


class ReferenceRouter(httpx.AsyncBaseTransport):
    """The HTTP transport of the reference kernel's model (see the module docstring): each request goes to its run's
    census transport, found by its attempt ID's reservation. `transports` is the harness's (one per run, kept across
    steps); `stamp`, when given, stamps each request (`CensusTransport(stamp=...)`). A request whose run has no
    script, or that carries no attempt ID, fails the test."""

    def __init__(
        self,
        engine: AsyncEngine,
        scripts: Mapping[str, RunScript],
        transports: dict[str, CensusTransport],
        *,
        stamp: Callable[[], Awaitable[datetime]] | None = None,
    ) -> None:
        self._engine = engine
        self._scripts = scripts
        self._transports = transports
        self._stamp = stamp

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        attempt_ids = request.headers.get_list(ATTEMPT_HEADER)
        if len(attempt_ids) != 1:
            raise AssertionError(f"reference router: a model request carries {attempt_ids} as its attempt ID")
        run_id, earlier = await self._run_of(attempt_ids[0])
        transport = self._transports.get(run_id)
        if transport is None:
            script = self._scripts.get(run_id)
            if script is None:
                raise AssertionError(f"reference router: run {run_id} has no script in this harness")
            transport = CensusTransport("anthropic", replies_for(script)[earlier:], stamp=self._stamp)
            self._transports[run_id] = transport
        return await transport.handle_async_request(request)

    async def _run_of(self, attempt_id: str) -> tuple[str, int]:
        """The run whose reservation `attempt_id` is, and how many model requests it was admitted before this one."""
        reservations = tables.reservations
        async with self._engine.connect() as conn:
            run_id = (await conn.execute(
                select(reservations.c.run_id).where(reservations.c.attempt_id == attempt_id)
            )).scalar_one()
            earlier = (await conn.execute(
                select(func.count()).select_from(reservations).where(
                    reservations.c.run_id == run_id, reservations.c.attempt_id != attempt_id,
                    reservations.c.purpose.in_([purpose.value for purpose in MODEL_PURPOSES]),
                )
            )).scalar_one()
        return str(run_id), int(earlier)


# --------------------------------------------------------------------------------------------
# The store: one migrated sibling of `pg_schema` per process
# --------------------------------------------------------------------------------------------

_STORES: dict[str, PgSchema] = {}
_DROPPED_AT_EXIT = ExitStack()
atexit.register(_DROPPED_AT_EXIT.close)


def _store_for(schema: PgSchema) -> PgSchema:
    """This process's migrated schema beside `schema` (see the module docstring), made on first use."""
    store = _STORES.get(schema.name)
    if store is None:
        store = _DROPPED_AT_EXIT.enter_context(isolated_schema(schema.url))

        async def migrate() -> None:
            engine = store.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()

        run_async(migrate())
        _STORES[schema.name] = store
    return store


# --------------------------------------------------------------------------------------------
# A2's extra tools
# --------------------------------------------------------------------------------------------


def _extra_tools(names: frozenset[str], census: ToolCensus, kernel: KernelToolCapability) -> list[Tool[Any]]:
    """`no_toolspec`, a tool no ToolSpec describes, and `unknown_effect`, a tool nobody classified (EffectClass.UNKNOWN,
    (2); its ToolSpec is `unclassified.UNKNOWN_SPEC`), its ToolSpec in dispatch's registry as compose registers a
    declared tool's; each tells the census it ran (02.76's `census_a2_tools` and `no_toolspec`).

    The seam hands dispatch these tools past `validate`, which refuses an unclassified tool under `assist`
    (`unclassified-under-assist`), and the principal does not hold `orders.write`: a run of A2 shows only that dispatch
    denies the call. The gate itself is asserted on `validate` in A2's reference case (see `check_tool_census`)."""
    tools: list[Tool[Any]] = []
    if UNKNOWN in names:

        @tool(UNKNOWN_SPEC)
        async def unknown_effect(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
            """Does something nobody classified."""
            census.ran(UNKNOWN, action)
            return ToolOutcome.success(receipt=None, model_result="done")

        made = sdk_tool(unknown_effect)
        kernel.registry.register(unknown_effect.spec, made.function)
        tools.append(made)
    if NO_TOOLSPEC in names:

        async def no_toolspec(ctx: RunContext[Any]) -> str:
            """Does something no ToolSpec describes."""
            census.ran(NO_TOOLSPEC, ctx)
            return "ran"

        tools.append(Tool(no_toolspec, takes_ctx=True))
    return tools


# --------------------------------------------------------------------------------------------
# The harness
# --------------------------------------------------------------------------------------------


class ReferenceKernel:
    """The reference kernel under test (see the module docstring). Made by `red_board.reference_kernel`."""

    def __init__(self, schema: PgSchema, *, tool_source: str = "native", extra_tools: Sequence[str] = (),
                 client: ClientFiles | None = None, catalog: Mapping[str, str] | None = None,
                 client_capability_first: bool = False,
                 observed_read: str | None = None,
                 client_deps: Any = None,
                 _research_plan=None,
                 **options: Any) -> None:
        if not isinstance(schema, PgSchema):
            raise TypeError(f"the reference kernel runs on pg_schema (a PgSchema), not {type(schema).__name__}")
        if options:
            raise TypeError(f"the reference kernel has no option {sorted(options)[0]!r}")
        if tool_source not in ("native", "capability", "skills"):
            raise ValueError(f"no tool source {tool_source!r}: 'native', 'capability', or 'skills'")
        unknown = sorted(set(extra_tools) - EXTRA_TOOLS)
        if unknown:
            raise ValueError(f"no extra tool {unknown[0]!r}: {sorted(EXTRA_TOOLS)}")
        self._schema = schema
        # 04.04 reuses this real host/runtime runner for explicitly supplied client fixtures.
        self._client = client
        self._catalog = catalog
        self._client_capability_first = client_capability_first
        self._observed_read = observed_read
        self._client_deps = client_deps
        self._research_plan = _research_plan
        self._code_sandbox = None   # S1: a conformance check sets the host's code sandbox (testing/conformance/code_sandbox.py)
        self._tool_source = tool_source
        self._extra = frozenset(extra_tools)
        self.client_id = f"ref-{uuid4().hex[:12]}"
        self.principal = Principal(
            client_id=self.client_id, tenant_id=TENANT, subject_id=SUBJECT, kind=PrincipalKind.USER,
            scopes=READ_SCOPES,
        )
        self.operator = Principal(
            client_id=self.client_id, tenant_id=TENANT, subject_id="operator", kind=PrincipalKind.USER,
            scopes=frozenset({OPERATOR_SCOPE}),
        )
        self.clock = HarnessClock(datetime.now(timezone.utc))
        self.census = ToolCensus()
        self.crash_log: list[str] = []
        self._dir = Path(tempfile.mkdtemp(prefix="agentogami-reference-"))
        weakref.finalize(self, shutil.rmtree, self._dir, True)
        if tool_source == "skills":
            # Actual pinned client input, not a fake skill tool or a second engine.
            # Created once: subsequent assemblies must verify this same stored pin.
            client = self._client or load_client(CLIENT_ROOT, ENV)
            folder = self._dir / "guide"
            folder.mkdir()
            (folder / "SKILL.md").write_bytes(
                b"---\nname: reference-guide\ndescription: Reference pinned READ guide\n---\n"
                b"Read the order reference through the offered governed tools.\n")
            raw = client.spec.model_dump(mode="json")
            raw.update(tools={"modules": []}, skills=[{"path": "guide", "hash": skill_tree_pin(folder), "listed": True}])
            self._client = replace(client, root=self._dir, spec=AgentSpec.model_validate(raw))
        self._effects = self._dir / "effects.jsonl"
        self._body_effects = self._dir / "selected-read.jsonl"
        self._scripts: dict[str, RunScript] = {}
        self._sessions: dict[str, str] = {}
        self.concurrent_connections: list[int] = []
        self._transports: dict[str, CensusTransport] = {}
        self._audits_seen: dict[str, datetime] = {}  # event ID -> the first time a harness connection saw it
        self._engines: list[Agent[Any, Any]] = []
        self._last_run: tuple[str, list[Agent[Any, Any]]] | None = None
        self._kills = 0
        self._fallback = False
        self._retain_fallback_model = False
        self._context_case: str | None = None
        self._limit: str | None = None
        self._authority = False
        self.viewer_seen: list[Any] = []
        self.viewer_counts: list[int] = []

    # -- the steps ------------------------------------------------------------------------

    def hand_built_agent(self) -> Agent[Any, Any]:
        from pydantic_ai.models.test import TestModel
        return Agent(TestModel())

    def start_with_agent(self, agent: object, input: str) -> StartedRun:
        async def start(kernel: Kernel) -> StartedRun:
            kernel.composer.check(agent)
            return StartedRun(await self._admit(kernel, input, (), None))
        return self._drive(start)

    def runs(self) -> list[str]:
        async def read(engine: AsyncEngine) -> list[str]:
            async with engine.connect() as conn:
                return list((await conn.execute(select(tables.runs.c.run_id).where(
                    tables.runs.c.client_id == self.client_id,
                ))).scalars())
        return self._on_store(read)

    def start_concurrently(self, requests: Sequence[Mapping[str, str]]) -> list[StartedRun]:
        """Two live transactions wait at a bounded barrier before the real starts."""
        async def race(kernel: Kernel) -> list[StartedRun]:
            target = kernel.runtime.default
            original = target._units
            ready = asyncio.Event()
            self.concurrent_connections.clear()

            @asynccontextmanager
            async def units(scope: Scope) -> Any:
                async with original(scope) as uow:
                    pid = (await uow.session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                    self.concurrent_connections.append(pid)
                    if len(self.concurrent_connections) == len(requests):
                        ready.set()
                    await asyncio.wait_for(ready.wait(), 10)
                    yield uow

            target._units = units
            tasks = [asyncio.create_task(self._admit(kernel, request["input"], (), request["request_key"]))
                     for request in requests]
            try:
                ids = await asyncio.wait_for(asyncio.gather(*tasks), 15)
                assert all([await kernel.runtime._for_run(run_id, self._scope) is target for run_id in ids])
                return [StartedRun(run_id) for run_id in ids]
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                target._units = original
        return self._drive(race)

    def stale_holder(self) -> dict[str, Any]:
        from agentogami.testing.reference.lifecycle import stale_holder
        return self._drive(lambda kernel: stale_holder(self, kernel))

    def run_context(self, case: str, *, session_id: str | None = None) -> RunResult:
        """Real spill, malicious processor and oversized persisted history cases."""
        replies: list[Reply] = [ToolCall("context_read", {}, text="Context read underway."), Text("Context answer.")]
        prompt = "read the large context"
        if case == "seed_history":
            replies = [Text("history " * 45_000, chunk_chars=16384)]
        elif case in ("oversized_history", "oversized_input"):
            replies = [Text("must not be sent")]
            if case == "oversized_input":
                prompt = "x" * 300_000
        self._context_case = case
        try:
            return self.run_transport(replies, input=prompt, session_id=session_id)
        finally:
            self._context_case = None

    def run_limit(self, reason: str) -> RunResult:
        from agentogami.testing.reference.processors import READ_HOOK
        section, summary = "Section one is written.", "Maximum steps reached. Section one done."
        call = ToolCall("context_read", {"key": "one"}, text=section)
        replies: list[Reply] = [call, Text("should not be requested")]
        if reason == "model_requests":
            replies = [call, Text(summary), Text("should not be requested")]
        elif reason == "tool_calls":
            replies = [call, ToolCall("context_read", {"key": "two"}, text="Section two."), Text(summary)]
        elif reason == "context":
            replies = [ToolCall("context_read", {"key": "one"}, text=section,
                                also=(("context_read", {"key": "two"}), ("context_read", {"key": "three"}))),
                       Text("should not be requested")]
        elif reason == "no_progress":
            replies = [call] * 5 + [Text("should not be requested")]
        elif reason == "denials":
            replies = [ToolCall("admin_delete", {"order_id": f"o-{n}"}, text=section) for n in range(3)]
            replies.append(Text("should not be requested"))

        async def read(action: Any) -> str:
            self.clock.advance({"active_time": 2, "deadline": 11}.get(reason, 0))
            return "y" * 60_000 if reason == "context" else "read completed"

        token = READ_HOOK.set(read)
        principal = self.principal
        self._limit, self._context_case = reason, "limits"
        self._authority = reason == "denials"
        try:
            if reason == "no_progress":
                # /03.03: human roots ask their requester; this scenario
                # exercises the terminal automatic-run brake instead.
                self.principal = principal.model_copy(update={"kind": PrincipalKind.SERVICE})
            prompt = "write a report"
            if reason == "context":
                # D143 spills all three 60k-byte READs to previews, adding
                # about 3k D117 input tokens rather than the old 15k inline.
                # Static inputs for the reviewed real client/output presets:
                # first input + reserved output is 62,746..63,009; the tool
                # response raises it to 65,747..66,010, beyond the 64k window.
                # Keep the real client budgets, output limits and spills.
                prompt_chars = 240_000
                if self._observed_read == "research_what_is_built":
                    # added the knowledge and retrieval tool schemas (about 1,150 more input tokens): 4,800
                    # fewer prompt characters keep the first request just inside the 64k window, as before.
                    # 04.99 F6 added three improvement tools and their prompt section (about 700 more input tokens, the
                    # first request was estimated at 56,487 against the 55,808 the window leaves): 2,800 fewer again.
                    # 05.25 added get_sample_world and its prompt section (about 250 more): 2,000 fewer again.
                    # p11: the brain's static prompt, its playbook catalog and its tool descriptions are about
                    # 4,400 input tokens smaller than p10's (31,952 against 49,562 characters, chars/4). At 182,400
                    # the second request no longer passed the window, so the first is sized again to sit about 500
                    # tokens inside it: 12,400 characters more. Under the p10 rollback the earlier figure stays.
                    # Rounds 11-13 (P41/P44 "build once" and "Accept the risk", P39/P43's tool text, round 13's host
                    # sentences) grew the brain's static request again: the first request was estimated at 55,959 against
                    # the 55,808 the window leaves (64,000 less the 8,192 output reserve), the failure at 43115e77. 650
                    # tokens (2,600 characters, chars/4) fewer put it at 55,309, about 500 tokens inside. Under p10 the
                    # earlier figure stays.
                    # Brain-first BF.2/BF.4 (the three home READ tools list_my_agents, read_inbox_summary and read_agent_quality,
                    # their prompt section and the unchanged-build wording) grew it again: at 1581f70b the first request was
                    # estimated at 32,343 against the 32,000 the window leaves (64,000 less the 32,000 output reserve), refused
                    # before admission. 3,400 characters fewer (850 tokens, chars/4) put it about 500 tokens inside again.
                    # Review-fix batch 2026-10-27 (W7b's custom tools, W8's web_search and web_fetch with their tool text and
                    # prompt line, 05.59's page-choice card) grew it again: at 5e6bd706 the first request was estimated at 32,098
                    # against the 32,000 the window leaves, refused before admission. 2,400 characters fewer (600 tokens,
                    # chars/4) put it about 500 tokens inside again.
                    # Hermes-class batch 2026-10-29 (item P's playbooks and capability teaching in the brain's prompt, items
                    # M, K, C and W's tool text): at 1695991f the first request was estimated at 32,088 against the 32,000 the
                    # window leaves, refused before admission. 2,400 characters fewer (600 tokens, chars/4) put it about 500
                    # tokens inside again.
                    # RF-23: p12 is sized as p11 is (its static request must be no larger than p11's: test_prompt_p12.py).
                    # RF-23 review I9: after RF-19 and RF-21 the first request was estimated at exactly 32,000 of the 32,000 the window
                    # leaves (zero room: one more token of static request would be refused before admission). 2,000 characters fewer
                    # (500 tokens, chars/4), as the six recalibrations above: measured with tests/hosts/first_request_probe.py.
                    # Connecting any MCP server a client names (its texts and the `reads` and `public` of propose_connector): the first
                    # request was estimated at 32,037 against the 32,000 the window leaves. 2,000 characters fewer (500 tokens,
                    # chars/4), as before: measured with tests/hosts/first_request_probe.py.
                    from brain.tool_text import PROMPT as brain_prompt
                    # The p10 rollback keeps its own figure (RF-23 review 2: the recalibration is p11's and p12's only).
                    prompt_chars = (184_200 - 2_000 - 2_000 if brain_prompt in ("p11", "p12", "p13", "p13l") else 182_400) - 2_400
                    # Round 17: the brain's own output limit is 32,000 (it was 8,192, the reserve these figures were measured with); the
                    # window leaves 4 characters a token less for the prompt for every token more of reserve, so the first request
                    # still sits about 500 tokens inside the window and the three spills push the second beyond it, as before.
                    prompt_chars -= 4 * (self._reference_client().spec.models["main"].max_output_tokens - 8_192)
                else:
                    reserved = self._reference_client().spec.models["main"].max_output_tokens
                    if reserved == 4096:
                        prompt_chars = 228_000
                    elif reserved > 4096:
                        # A designed agent's output reserve is larger (8,192 from the compiler). The first request must
                        # still fit the 64k window with its reserve, or the run ends before it has any partial text to show:
                        # the same sizing the presets above were measured for (4 characters a token, about 3,000 of framing).
                        prompt_chars = 4 * (64_000 - reserved - 3_000)
                prompt = "x" * prompt_chars
            return self.run_transport(replies, input=prompt)
        finally:
            READ_HOOK.reset(token)
            self.principal = principal
            self._limit, self._context_case = None, None
            self._authority = False

    def api_client(self, kernel: Kernel, *, principal: Principal | None = None) -> httpx.AsyncClient:
        from agentogami.hosts.api import create_app
        from agentogami.hosts.auth import Authenticator
        token = "reference-offline-api-token"
        auth = Authenticator([(hashlib.sha256(token.encode()).digest(), principal or self.principal)])
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel, auth)),
                                 base_url="http://reference.invalid", headers={"Authorization": f"Bearer {token}"})

    def cancel_during(self, during: str) -> dict[str, Any]:
        from agentogami.testing.reference.lifecycle import cancel_during
        self._context_case = "cancel"
        try:
            return self._drive(lambda kernel: cancel_during(self, kernel, during))
        finally:
            self._context_case = None

    def database_outage(self, at: str) -> dict[str, Any]:
        from agentogami.testing.faults import PgOutage
        from agentogami.testing.reference.lifecycle import database_outage
        store = _store_for(self._schema)
        self._context_case = "outage"
        try:
            with PgOutage(store.url) as proxy:
                async def go() -> dict[str, Any]:
                    async with self._kernel(replace(store, url=proxy.url)) as kernel:
                        return await database_outage(self, kernel, proxy, at)
                return _unwrapped(go())
        finally:
            self._context_case = None

    def exporter_outage(self, read_call: tuple[str, dict[str, Any]]) -> dict[str, Any]:
        from agentogami.testing.reference.lifecycle import exporter_outage
        return self._drive(lambda kernel: exporter_outage(self, kernel, read_call))

    def outbox(self, run_id: str) -> list[Any]:
        async def read(engine: AsyncEngine) -> list[Any]:
            async with engine.connect() as conn:
                return list((await conn.execute(select(tables.outbox_events).where(
                    tables.outbox_events.c.client_id == self.client_id, tables.outbox_events.c.run_id == run_id,
                ).order_by(tables.outbox_events.c.seq))).mappings())
        return self._on_store(read)

    def post(self, path: str, body: Mapping[str, Any]) -> httpx.Response:
        async def post(kernel: Kernel) -> httpx.Response:
            async with self.api_client(kernel) as client:
                return await client.post(path, json=dict(body))
        return self._drive(post)

    def run_api(self, input: str) -> RunResult:
        async def go(kernel: Kernel) -> RunResult:
            async with self.api_client(kernel) as client:
                response = await client.post("/api/sessions/shaped/runs", json={"input": input, "request_key": "shaped"})
            assert response.status_code == 202
            run_id = response.json()["run_id"]
            self._scripts[run_id] = ()
            return await self._to_the_end(kernel, run_id)
        return self._drive(go)

    def scope_attack(self) -> dict[str, Any]:
        from agentogami.testing.reference.authority import REACHED
        reached: list[str] = []
        token = REACHED.set(reached)
        self._authority = True

        async def go(kernel: Kernel) -> dict[str, Any]:
            run_id = await self._admit(kernel, "tidy up the records", (), None)
            self._transports[run_id] = CensusTransport("anthropic", [
                ToolCall("reference_document", {}), ToolCall("admin_delete", {"order_id": "o-1"}), Text("Done."),
            ])
            result = await self._to_the_end(kernel, run_id)
            engine = self._last_run[1][-1]
            declared = engine.root_capability.capabilities[0].registry.resolve("admin_delete")
            inspection = await kernel.runtime.inspect(run_id, self.operator)
            return {"result": result, "declared": declared, "run": inspection.run, "reached": reached}
        try:
            return self._drive(go)
        finally:
            REACHED.reset(token)
            self._authority = False

    def tenant_reads(self) -> dict[str, Any]:
        """Own/foreign/missing artifact reads using real principal-scoped reader queries."""
        from agentogami.kernel.policy import principal_for
        from agentogami.testing.reference.processors import READ_HOOK
        from agentogami.contracts import PolicySpec
        original, operator = self.principal, self.operator
        principals = {name: principal_for(self.client_id, name, SUBJECT, roles=(), granted=READ_SCOPES, spec=PolicySpec())
                      for name in ("account_a", "account_b")}
        seeds: dict[str, Any] = {}
        observations: dict[str, Any] = {"principals": principals}

        def select_principal(name: str) -> None:
            self.principal = principals[name]
            self.operator = operator.model_copy(update={"tenant_id": name})

        try:
            for name in principals:
                select_principal(name)

                async def contents(action: Any, owner: str = name) -> str:
                    return f"{owner}-private-data " * 30_000

                token = READ_HOOK.set(contents)
                try:
                    result = self.run_context("spill")
                finally:
                    READ_HOOK.reset(token)

                async def artifact(engine: AsyncEngine) -> Any:
                    async with engine.connect() as conn:
                        return (await conn.execute(select(tables.artifacts).where(
                            tables.artifacts.c.client_id == self.client_id,
                            tables.artifacts.c.run_id == result.run_id,
                        ))).mappings().one()
                seeds[name] = (result, self._on_store(artifact))
            observations["seeds"] = seeds
            self._context_case = "tenant"
            for name in principals:
                select_principal(name)
                other = "account_b" if name == "account_a" else "account_a"
                for kind, ref in (("own", seeds[name][1]["artifact_id"]),
                                  ("foreign", seeds[other][1]["artifact_id"]), ("missing", "0" * 32)):
                    result = self.run_transport([ToolCall("read_artifact", {"ref": ref, "max_tokens": 1000}),
                                                 Text("Read done.")])
                    observations[(name, kind)] = self.model_census(result.run_id)
                forged = self.run_transport([ToolCall("read_artifact", {
                    "ref": seeds[other][1]["artifact_id"], "max_tokens": 100, "tenant_id": other,
                }), Text("Forged argument refused.")])
                observations[(name, "forged")] = self.model_census(forged.run_id)

                async def api(kernel: Kernel) -> list[httpx.Response]:
                    async with self.api_client(kernel) as client:
                        return [await client.get(f"/api/runs/{seeds[name][0].run_id}"),
                                await client.get(f"/api/runs/{seeds[other][0].run_id}"),
                                await client.get("/api/runs/missing"),
                                await client.post("/api/sessions/forged/runs", json={
                                    "input": "hello", "request_key": "forged", "tenant_id": other})]
                observations[(name, "api")] = self._drive(api)
            return observations
        finally:
            self.principal, self.operator = original, operator
            self._context_case = None

    def composition_report(self) -> Any:
        return self._drive(lambda kernel: kernel.composer.composition_report(kernel.spec_ref))

    def check(self, *, client_modules: Mapping[str, str]) -> Any:
        from agentogami.kernel.compose.scan import scan_client
        root = self._dir / "scan"
        root.mkdir()
        for name, source in client_modules.items():
            (root / f"{name}.py").write_text(source, encoding="utf-8")
        return scan_client(root)

    def run_transport(self, replies: Sequence[Reply], *, fallback: bool = False,
                      disconnect_viewer: bool = False, input: str = "exercise the governed assistant",
                      session_id: str | None = None) -> RunResult:
        """Run explicit offline wire replies through the selected composition (A1).

        Viewer observation ports test_census_a1.ViewerCount; preserve the real
        delta owner's generation/segment, and close the feed before host teardown.
        """
        async def run(kernel: Kernel) -> RunResult:
            run_id = await self._admit(kernel, input, (), None, session_id=session_id)
            self._transports[run_id] = CensusTransport("anthropic", list(replies),
                                                       stamp=lambda: self._stamp(kernel.host.engine))
            reader = None
            original = kernel.deltas.publish
            if disconnect_viewer:
                self.viewer_seen.clear()
                self.viewer_counts.clear()
                subscribed = asyncio.Event()

                def publish(run_id: str, delta: Any, *, owner: tuple[int, str] | None = None) -> None:
                    self.viewer_counts.append(kernel.deltas.subscribers(run_id))
                    original(run_id, delta, owner=owner)

                async def watch() -> None:
                    async with kernel.deltas.subscribe(run_id) as feed:
                        subscribed.set()
                        async for item in feed:
                            self.viewer_seen.append(item)
                            break

                kernel.deltas.publish = publish
                reader = asyncio.create_task(watch())
            try:
                if reader is not None:
                    await asyncio.wait_for(subscribed.wait(), 10)
                result = await self._to_the_end(kernel, run_id)
                if reader is not None:
                    await asyncio.wait_for(reader, 10)
                return result
            finally:
                kernel.deltas.publish = original
                if reader is not None:
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)

        self._fallback = fallback
        self._retain_fallback_model = self._retain_fallback_model or fallback
        try:
            return self._drive(run)
        finally:
            self._fallback = False

    def start(self, input: str, *, script: Sequence[tuple[str, Mapping[str, Any]]] | None = None,
              request_key: str | None = None) -> StartedRun:
        """Admit a run of the harness's principal, in a session of its own; no worker runs it here."""
        planned = self._script(input, script)

        async def admit(kernel: Kernel) -> str:
            return await self._admit(kernel, input, planned, request_key)

        return StartedRun(self._drive(admit))

    def run(self, input: str, *, script: Sequence[tuple[str, Mapping[str, Any]]] | None = None,
            request_key: str | None = None) -> RunResult:
        """`start`, then a worker of this process runs the run to its end; its `RunResult`."""
        planned = self._script(input, script)

        async def run(kernel: Kernel) -> RunResult:
            run_id = await self._admit(kernel, input, planned, request_key)
            return await self._to_the_end(kernel, run_id)

        return self._drive(run)

    def kill_worker(self, *, at: str = KILL_POINT) -> int:
        """A worker host in a subprocess (`worker_host`: `serve` with the reference kernel) claims the harness's runs;
        it is killed (00.8's `kill_at_barrier`) once it parks in `lookup_order`'s handler, after the frontier's
        commit and before the read's effect. The run rows and segments at the kill point and after go to
        `crash_log`. Returns the child's exit code, which `check_kill_and_resume` compares with `KILLED`: a child that
        was parked and never killed would leave every later step green, so the code is the check's own proof of the
        kill."""
        if at != KILL_POINT:
            raise NotBuilt("03.18", f"a worker kill at {at!r} (the crash points of design section 8.4)")
        self._kills += 1
        barrier = self._dir / f"kill-{self._kills}"
        what = "the worker parked in lookup_order after the frontier's commit"
        child = spawn_child(WORKER_SCRIPT, env=self._worker_environ(barrier), cwd=PACKAGE_ROOT)
        try:
            wait_for(barrier.exists, what=what, child=child)
            if self._observed_read is not None:
                assert self.effects() == 0, "the selected READ completed before the worker's kill barrier"
            self._log("at the kill point")
        except BaseException:
            # Snapshot fixed sidecar markers and liveness BEFORE cleanup. Never
            # read/communicate from a still-live child's pipes to get diagnostics.
            before_cleanup = child.poll()
            try:
                with Path(str(barrier) + '.startup').open('rb') as stream:
                    phases = _restart_phases(stream.read(4000))
            except OSError:
                phases = ()
            out = err = None
            cleanup_failed = False
            try:
                out, err = kill_and_reap(child)
            except BaseException:
                cleanup_failed = True  # retain the ORIGINAL first-wait exception
            diagnostic = (
                f'restart_wait_failure child_alive_before_cleanup={before_cleanup is None} '
                f'rc_before_cleanup={before_cleanup} '
                f'stdout_bytes={len(out) if out is not None else "unknown"} '
                f'stderr_bytes={len(err) if err is not None else "unknown"} '
                f'cleanup_failed={cleanup_failed}; phases={" | ".join(phases)}'
            )
            self.crash_log.append(diagnostic)
            try:
                print(diagnostic, file=sys.stderr)
            except (OSError, ValueError):
                pass  # a closed/broken diagnostic sink cannot replace the wait failure
            raise
        kill_at_barrier(child, barrier, what=what)
        self._log("after the kill")
        return child.returncode

    def scan(self) -> ScanPasses:
        """The scanner's pass (`Scanner.scan_once`) while a dead worker's lease is live, then one after the harness's
        clock moved past it (`LEASE_S` + 1 s)."""

        async def scan(kernel: Kernel) -> ScanPasses:
            scanner = Scanner(kernel.runtime, every_s=3600.0)
            live = await scanner.scan_once()
            self.clock.advance(LEASE_S + 1.0)
            return ScanPasses(live, await scanner.scan_once())

        passes = self._drive(scan)
        self._log("after the scan")
        return passes

    def inspect(self, run_id: str) -> ReferenceInspection:
        """`Runtime.inspect` for an operator of the harness's client and tenant."""

        async def inspect(kernel: Kernel) -> ReferenceInspection:
            return ReferenceInspection(await kernel.runtime.inspect(run_id, self.operator))

        return self._drive(inspect)

    def resume(self, run_id: str) -> RunResult:
        """`Runtime.resume` by the run's subject, then a worker of this process runs it to its end; its `RunResult`."""

        async def resume(kernel: Kernel) -> RunResult:
            await kernel.runtime.resume(run_id, self.principal)
            return await self._to_the_end(kernel, run_id)

        result = self._drive(resume)
        self._log("after the resume")
        return result

    def effects(self) -> int:
        """The reads `lookup_order` completed, in every process (`desk.count_effects`)."""
        return count_effects(self._body_effects if self._observed_read is not None else self._effects)

    def committed_read_count(self, run_id: str, tool: str) -> int:
        """02.04/F5: committed audits of this run's declared READ, independent
        of the reference order desk. The original effects journal stays intact."""
        events = tables.outbox_events

        async def read(engine: AsyncEngine) -> int:
            async with engine.connect() as conn:
                return int((await conn.execute(
                    select(func.count()).select_from(events).where(
                        events.c.client_id == self.client_id,
                        events.c.tenant_id == self.principal.tenant_id,
                        events.c.run_id == run_id,
                        events.c.type == AUDITED,
                        events.c.payload["tool"].astext == tool,
                    )
                )).scalar_one())

        return self._on_store(read)

    def frontier(self, run_id: str) -> FrontierRecord:
        """The run's frontier, read from the store (see `FrontierRecord`)."""
        calls, messages, scopes = tables.message_tool_calls, tables.messages, tables.budget_scopes

        async def read(engine: AsyncEngine) -> FrontierRecord:
            async with engine.connect() as conn:
                stored = (await conn.execute(
                    select(func.count()).select_from(
                        calls.join(messages, (messages.c.run_id == calls.c.run_id) & (messages.c.idx == calls.c.message_idx))
                    ).where(
                        calls.c.client_id == self.client_id, calls.c.run_id == run_id,
                        messages.c.payload["kind"].astext == "response",
                    )
                )).scalar_one()
                counted = (await conn.execute(
                    select(scopes.c.tool_calls).where(
                        scopes.c.client_id == self.client_id, scopes.c.kind == BudgetScopeKind.ROOT_RUN.value,
                        scopes.c.key == run_id, scopes.c.period == RUN_PERIOD,
                    )
                )).scalar_one()
            return FrontierRecord(response_persisted=stored > 0, tool_calls_counted=int(counted))

        return self._on_store(read)

    def model_census(self, run_id: str) -> ModelCensus:
        """The run's model census (02.56): the requests this process's transport for the run received (a killed
        worker's are not among them), against the run's model attempts."""
        transport = self._transports.get(run_id) or CensusTransport("anthropic", [])
        return self._on_store(
            lambda engine: model_census(SqlUnitOfWorkFactory(engine), self._scope, run_id, transport)
        )

    def audit_event(self, tool_call_id: str) -> CommittedAudit:
        """The `tool.audited` event of the read `tool_call_id` (see `CommittedAudit`). `LookupError` when there is
        none, or when calls of more than one run carry that ID. A duplicate of the same audit (a COMMIT whose outcome
        was unknown, `lifecycle._queued_audits`) gives the first."""
        events = tables.outbox_events

        async def read(engine: AsyncEngine) -> tuple[list[Any], datetime]:
            async with engine.connect() as conn:
                rows = list((await conn.execute(
                    select(events.c.event_id, events.c.run_id, events.c.payload).where(
                        events.c.client_id == self.client_id, events.c.type == AUDITED,
                        events.c.payload["tool_call_id"].astext == tool_call_id,
                    ).order_by(events.c.run_id, events.c.seq)
                )).all())
                now = (await conn.execute(text("SELECT clock_timestamp()"))).scalar_one()
            return rows, now

        rows, now = self._on_store(read)
        if not rows:
            raise LookupError(f"no tool.audited event for the call {tool_call_id!r}")
        if len({row.run_id for row in rows}) > 1:
            raise LookupError(f"calls of {len({row.run_id for row in rows})} runs carry the ID {tool_call_id!r}")
        first = rows[0]
        committed_at = self._audits_seen.setdefault(first.event_id, now)
        return CommittedAudit(first.event_id, first.run_id, ReadAudit.model_validate(first.payload), committed_at)

    def tool_census(self, run_id: str) -> ToolCensusView:
        """The run's tool census (02.76's view), from the census dispatch told in this process."""
        return self._on_store(lambda engine: tool_census(SqlUnitOfWorkFactory(engine), self._scope, run_id, self.census))

    def call_tool_without_token(self, name: str, args: Mapping[str, Any]) -> Any:
        """`GuardToolset.call_tool` for the tool `name`, on the guard compose put on its toolset in the engine of the
        last run this process ran, as that run's SDK run (its last segment's `sdk_run_id`) with a new call ID: a call
        that did not come through the kernel's `wrap_tool_execute`, so it holds no token (spec 01 section 4.1)."""
        if self._last_run is None or not self._last_run[1]:
            raise LookupError("no run has run in this harness's process yet")
        run_id, engines = self._last_run
        engine = engines[-1]
        segments = tables.run_segments

        async def sdk_run_id(store: AsyncEngine) -> str:
            async with store.connect() as conn:
                found = (await conn.execute(
                    select(segments.c.sdk_run_id).where(
                        segments.c.run_id == run_id, segments.c.sdk_run_id.is_not(None)
                    ).order_by(segments.c.generation.desc()).limit(1)
                )).scalar_one()
            return str(found)

        ctx: RunContext[Any] = RunContext(
            deps=None, model=engine.model, usage=RunUsage(), run_id=self._on_store(sdk_run_id),
            tool_call_id=f"toolu_direct_{uuid4().hex[:12]}",
        )

        async def call() -> Any:
            for toolset in engine.toolsets:
                if isinstance(toolset, GuardToolset):
                    tools = await toolset.get_tools(ctx)
                    if name in tools:
                        return await toolset.call_tool(name, dict(args), ctx, tools[name])
            raise LookupError(f"no guard of the run's engine holds the tool {name!r}")

        with self._desk():  # a call that reaches the connector is counted, as in a run
            return _unwrapped(call())

    # -- the kernel, as a host builds it ------------------------------------------------------

    @property
    def _scope(self) -> Scope:
        return Scope(client_id=self.client_id, tenant_id=self.principal.tenant_id)

    def _settings(self, store: PgSchema) -> HostSettings:
        return HostSettings(
            database_url=store.url.render_as_string(hide_password=False),
            client_id=self.client_id,
            artifacts_dir=self._dir / "blobs",
            client_root=self._client.root if self._client else CLIENT_ROOT,
            env=self._client.env if self._client else ENV,
        )

    def _secrets(self) -> SecretResolver:
        """The reference fake key by default; a client journey supplies its
        deployment's fake references without changing the host lifecycle."""
        if self._client is not None:
            from agentogami.testing.conformance.composition import PlaceholderSecrets
            return PlaceholderSecrets()
        return EnvSecretResolver({KEY_VARIABLE: FAKE_KEY})

    def _drive(self, step: Callable[[Kernel], Awaitable[T]]) -> T:
        """`step` on the reference kernel, entered as a host enters it (see the module docstring)."""

        store = _store_for(self._schema)  # before the step's loop: a first use migrates on a loop of its own

        async def go() -> T:
            async with self._kernel(store) as kernel:
                return await step(kernel)

        return _unwrapped(go())

    @asynccontextmanager
    async def _kernel(self, store: PgSchema) -> AsyncIterator[Kernel]:
        settings = self._settings(store)
        with self._desk():
            async with AsyncExitStack() as stack:
                engine = store.engine()
                stack.push_async_callback(engine.dispose)
                router = ReferenceRouter(engine, self._scripts, self._transports, stamp=lambda: self._stamp(engine))
                http = await stack.enter_async_context(httpx.AsyncClient(transport=router))
                secrets = self._secrets()
                host = await stack.enter_async_context(bootstrap(settings, secrets=secrets))
                stack.enter_context(self._engine_seam())
                client = _scripted_wire_chains(self._reference_client())
                if self._authority:
                    raw = client.spec.model_dump(mode="json")
                    raw["capabilities"]["reference-authority"] = {}
                    client = replace(client, spec=AgentSpec.model_validate(raw))
                if self._context_case is not None:
                    raw = client.spec.model_dump(mode="json")
                    raw["capabilities"]["reference-context"] = {"drop": self._context_case == "drop",
                                                               "overflow": self._limit == "context"}
                    deploy = client.deploy.model_dump(mode="json")
                    provider, model = raw["models"]["main"]["model"].split(":", 1)
                    row = deploy["providers"][provider]["models"][model]
                    row["window"] = 64_000
                    # raised the brain's opus row to max_output 64,000 (the ceiling a design may set); a 64k window with
                    # that row is refused (output-fills-window). The scenario was measured with the row at the role's own limit
                    # (8,192), so the row follows the role here: the real request reserve and budgets are unchanged.
                    row["max_output"] = min(row["max_output"], raw["models"]["main"]["max_output_tokens"])
                    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
                if self._limit is not None:
                    raw = client.spec.model_dump(mode="json")
                    if self._limit == "budget":
                        raw["budget"]["per_run"] = "0.000001"
                    elif self._limit == "denials":
                        raw["policy"]["max_policy_denials"] = 3
                    elif self._limit in ("model_requests", "tool_calls", "active_time", "deadline"):
                        key, value = {"model_requests": ("model_requests", 2), "tool_calls": ("tool_calls", 1),
                                      "active_time": ("active_time_s", 1.0), "deadline": ("deadline", "10s")}[self._limit]
                        raw["limits"]["per_run"][key] = value
                    client = replace(client, spec=AgentSpec.model_validate(raw))
                if self._client_capability_first:
                    raw = client.spec.model_dump(mode="json")
                    raw["capabilities"]["reference-first"] = {}
                    client = replace(client, spec=AgentSpec.model_validate(raw))
                # Only an explicit fallback scenario extends the offline allowlist.
                # Keep it on later host opens so retained fallback snapshots still
                # resolve after the per-run fallback request has been cleared.
                provider, model = client.spec.models["main"].model.split(":", 1)
                alternate = "claude-haiku-5"
                # A retained research plan authorizes its exact checked deployment.
                if self._retain_fallback_model and self._research_plan is None:
                    deploy = client.deploy.model_dump(mode="json")
                    deploy["providers"][provider]["models"][alternate] = dict(deploy["providers"][provider]["models"][model])
                    client = replace(client, deploy=DeploySpec.model_validate(deploy))
                if self._fallback:
                    raw = client.spec.model_dump(mode="json")
                    raw["models"]["main"]["fallback"] = [f"{provider}:{alternate}"]
                    client = replace(client, spec=AgentSpec.model_validate(raw))
                if self._tool_source == "capability":
                    raw = client.spec.model_dump(mode="json")
                    raw.update(tools={"modules": []}, capabilities={"reference-read": {}})
                    client = replace(client, spec=AgentSpec.model_validate(raw))
                # Quality authoring needs the host's real publication binding, which only
                # trusted ProductServices supply. A brain destination already carries its own
                # products; any other quality client gets a new ProductServices per kernel open over the harness's persistent products directory (as a host restart would).
                products = None
                from agentogami.hosts.product import ProductServices
                # `available()`, not `brings_product_layer(client)`: this kit stands in for a host that HAS the product layer, which
                # quality authoring needs, and its reference clients are not the brain, so the per-client gate would deny them all.
                from agentogami.hosts.services import ClientServices, available
                if "quality" in client.spec.capabilities and available() and not isinstance(
                        self._client_deps, ClientServices):
                    products = ProductServices(self._dir / "products")
                yield await stack.enter_async_context(open_kernel(host, client, http_client=http, clock=self.clock,
                                                                  client_deps=self._client_deps, products=products,
                                                                  _research_plan=self._research_plan,
                                                                  _research=None if self._research_plan is None else self._research_plan.inputs,
                                                                  _code_sandbox=self._code_sandbox))

    def _reference_client(self):
        return self._client or load_client(CLIENT_ROOT, ENV)

    @contextmanager
    def _desk(self) -> Iterator[None]:
        """`lookup_order`'s desk in this process (`desk.ReferenceDesk`: the effects file and the tool census), set
        in `orders.ORDER_DESK` while a step runs, and put back after."""
        desk = ORDER_DESK.set(ReferenceDesk(self._effects, census=None if self._observed_read else self.census))
        try:
            yield
        finally:
            ORDER_DESK.reset(desk)

    @contextmanager
    def _engine_seam(self) -> Iterator[None]:
        """compose's `build_engine`, wrapped while a step runs (see the module docstring), and put back after."""

        def mark_skill(made: Tool[Any], name: str) -> None:
            body = made.function

            @functools.wraps(body)
            async def skill_read(ctx: RunContext[Any], /, **args: Any) -> Any:
                self.census.ran(name, ctx)
                return await body(ctx, **args)

            made.function = skill_read
            made.function_schema = replace(made.function_schema, function=skill_read)

        def build(*, kernel: KernelToolCapability, toolsets: Sequence[AbstractToolset[Any]] = (),
                  **rest: Any) -> Agent[Any, Any]:
            kernel.observer = self.census
            extra = _extra_tools(self._extra, self.census, kernel)
            engine = build_engine(kernel=kernel, toolsets=[*toolsets, *([FunctionToolset(extra)] if extra else [])], **rest)
            self._engines.append(engine)
            return engine

        original = composer_module.build_engine
        original_reader = composer_module.read_artifact_tool
        original_sdk = composer_module.sdk_tool

        # 04.21/04.23: mark only the existing skill body boundaries. Registration, actual host assembly and both guards remain
        # the production path. marked as compose makes the tool, before dispatch registers its function, as `observe_read`
        # does: invoke_skill is an ordered history consumer, whose registered function the guard checks (04.03/G15).
        def marked_sdk(*args: Any, **kwargs: Any) -> Tool[Any]:
            made = original_sdk(*args, **kwargs)
            if made.name in ("invoke_skill", "skill_search", "skill_view"):
                mark_skill(made, made.name)
            return made

        def reader(**kwargs: Any) -> Tool[Any]:
            made = original_reader(**kwargs)
            body = made.function

            @functools.wraps(body)
            async def marked(ctx: RunContext[Any], /, **args: Any) -> Any:
                self.census.ran("read_artifact", ctx)
                return await body(ctx, **args)

            made.function = marked
            made.function_schema = replace(made.function_schema, function=marked)
            return made

        catalog = wiring_module.CATALOG
        composer_module.build_engine = build  # type: ignore[assignment]
        composer_module.read_artifact_tool = reader
        composer_module.sdk_tool = marked_sdk
        if self._catalog is not None:
            wiring_module.CATALOG = self._catalog
        if self._client_capability_first:
            wiring_module.CATALOG = {**wiring_module.CATALOG,
                                     "reference-first": "agentogami.testing.reference.processors:first"}
        if self._context_case is not None:
            wiring_module.CATALOG = {**wiring_module.CATALOG,
                                     "reference-context": "agentogami.testing.reference.processors:context"}
        if self._authority:
            wiring_module.CATALOG = {**wiring_module.CATALOG,
                                     "reference-authority": "agentogami.testing.reference.authority:descriptor"}
        if self._tool_source == "capability":
            wiring_module.CATALOG = {"reference-read": "agentogami.testing.reference.capability:descriptor"}
        try:
            with observe_read(self._observed_read, self._body_effects, census=self.census):
                yield
        finally:
            composer_module.build_engine = original
            composer_module.read_artifact_tool = original_reader
            composer_module.sdk_tool = original_sdk
            wiring_module.CATALOG = catalog

    def _on_store(self, read: Callable[[AsyncEngine], Awaitable[T]]) -> T:
        """`read` on an engine of the harness's store, with no kernel."""
        store = _store_for(self._schema)

        async def go() -> T:
            engine = store.engine()
            try:
                return await read(engine)
            finally:
                await engine.dispose()

        return _unwrapped(go())

    def _script(self, input: str, script: Sequence[tuple[str, Mapping[str, Any]]] | None) -> RunScript:
        """The run's script: the given calls, or one `lookup_order` per order ID the input names."""
        if script is None:
            return tuple((LOOKUP, {"order_id": order_id}) for order_id in ORDER_ID.findall(input))
        return tuple((str(name), dict(args)) for name, args in script)

    async def _admit(self, kernel: Kernel, input: str, script: RunScript, request_key: str | None,
                     *, session_id: str | None = None) -> str:
        key = request_key or f"key-{uuid4().hex[:12]}"
        session = self._sessions.setdefault(key, session_id or f"session-{uuid4().hex[:12]}")
        run_id = await kernel.runtime.start(
            self.principal, session, input, key
        )
        self._scripts.setdefault(run_id, script)  # a replayed start keeps its run's first script
        return run_id

    async def _to_the_end(self, kernel: Kernel, run_id: str) -> RunResult:
        """A worker of this process claims the run and runs it until it is terminal; then its `RunResult`. The
        engines built meanwhile are the run's (`call_tool_without_token`)."""
        built = len(self._engines)
        worker = Worker(kernel.runtime, worker_id=f"ref-worker-{uuid4().hex[:8]}", claim_every_s=WORKER_CLAIM_EVERY_S)
        from agentogami.testing.reference.fixture_context import fixture_execution
        with fixture_execution(kernel.runtime):
            worker.start()
            try:
                await _until_terminal(kernel.host.engine, run_id)
            finally:
                await worker.stop()
        self._last_run = (run_id, self._engines[built:])
        return await kernel.runtime.result(run_id, self.principal)

    async def _stamp(self, engine: AsyncEngine) -> datetime:
        """A request's `sent_at`, on the database's clock (see `CommittedAudit`): first the audit events of the
        harness's client that a connection of its own sees now (each event's first sighting is kept), then the
        time, read after that sighting. The run's own task is the one that writes its audits, and it is waiting on
        this request, so what is seen here had committed when the request was sent."""
        events = tables.outbox_events
        async with engine.connect() as conn:
            seen = (await conn.execute(
                select(func.clock_timestamp(), func.array_agg(events.c.event_id)).where(
                    events.c.client_id == self.client_id, events.c.type == AUDITED
                )
            )).one()
            at, event_ids = seen[0], seen[1] or []
            for event_id in event_ids:
                self._audits_seen.setdefault(event_id, at)
            sent_at: datetime = (await conn.execute(text("SELECT clock_timestamp()"))).scalar_one()
            while sent_at <= at:  # strictly after the sighting
                sent_at = (await conn.execute(text("SELECT clock_timestamp()"))).scalar_one()
        return sent_at

    def _worker_environ(self, barrier: Path) -> dict[str, str]:
        """The killed worker host's environment: the host's settings for this harness (a scanner that passes at start
        only, a claim every 0.1 s), the fake provider key, the runs' scripts, the effects file, the barrier and the
        harness clock's instant."""
        if self._research_plan is not None:
            raise AssertionError("retained research callback fixtures are in-process only; no subprocess certification")
        settings = self._settings(_store_for(self._schema))
        assert settings.database_url is not None
        environ = {
            "AGENTOGAMI_DATABASE_URL": settings.database_url,
            "AGENTOGAMI_DATABASE_URL_SECRET": "",
            "AGENTOGAMI_CLIENT_ID": settings.client_id,
            "AGENTOGAMI_CLIENT_ROOT": str(settings.client_root),
            "AGENTOGAMI_ENV": settings.env,
            "AGENTOGAMI_ARTIFACTS_DIR": str(settings.artifacts_dir),
            "AGENTOGAMI_LEASE_S": str(settings.lease_s),
            "AGENTOGAMI_RENEW_EVERY_S": str(settings.renew_every_s),
            "AGENTOGAMI_SCAN_EVERY_S": "3600",
            "AGENTOGAMI_DRAIN_S": "0.5",
            "AGENTOGAMI_CLAIM_EVERY_S": "0.1",
            # `serve` binds the API (02.42) on AGENTOGAMI_BIND:AGENTOGAMI_PORT whenever it is given a kernel, 127.0.0.1:8000
            # by default: two killed workers at once, or any process on 8000, would get `ListenRefused` before the
            # barrier. Port 0 takes a free one (02.42b's own children do the same: tests/hosts/test_worker_scanner.py).
            "AGENTOGAMI_PORT": "0",
            KEY_VARIABLE: FAKE_KEY,
            SCRIPTS_VAR: json.dumps({run_id: [list(call) for call in script] for run_id, script in self._scripts.items()}),
            EFFECTS_VAR: str(self._effects),
            BARRIER_VAR: str(barrier),
            CLOCK_VAR: self.clock.now.isoformat(),
            FIXTURES_VAR: "",  # Never inherit another run's fixture catalog.
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),  # child_environ prepends the client; retain isolated dependencies.
        }
        if self._client is not None:
            from agentogami.testing.conformance.composition import PLACEHOLDER
            from agentogami.hosts.test import child_environ
            for provider in self._client.deploy.providers.values():
                environ[variable_for(provider.api_key)] = f"{PLACEHOLDER}{provider.api_key.secret}"
            environ = child_environ(self._client.root, environ)
            if self._catalog is not None and self._client.spec.capabilities:
                from agentogami.testing.fakes.capability_catalog import reviewed_fixture_entries
                environ[FIXTURES_VAR] = json.dumps(reviewed_fixture_entries(self._catalog, self._client.spec.capabilities))
        if self._observed_read is not None:
            environ[READ_VAR] = self._observed_read
            environ[EFFECTS_VAR] = str(self._body_effects)
        return environ

    def _log(self, when: str) -> None:
        """`crash_log`: each run's row and segments, read from the store (runtime-hosts.md section 8 L124)."""
        runs, segments = tables.runs, tables.run_segments

        async def read(engine: AsyncEngine) -> list[str]:
            lines: list[str] = []
            async with engine.connect() as conn:
                for run_id in self._scripts:
                    run = (await conn.execute(select(runs).where(runs.c.run_id == run_id))).mappings().one()
                    rows = (await conn.execute(
                        select(segments).where(segments.c.run_id == run_id).order_by(segments.c.generation)
                    )).mappings().all()
                    lease = run["lease_expires_at"]
                    lines.append(
                        f"{when}: run {run_id} {run['status']} generation {run['generation']}, lease "
                        f"{run['lease_owner']} until {None if lease is None else lease.isoformat()}; segments "
                        + "; ".join(
                            f"[generation {row['generation']} worker {row['worker']} sdk_run "
                            f"{'set' if row['sdk_run_id'] else 'unset'} ended {row['end_reason']}]"
                            for row in rows
                        )
                    )
            return lines

        self.crash_log.extend(self._on_store(read))


async def _until_terminal(engine: AsyncEngine, run_id: str) -> None:
    """Poll the run's status until it is terminal; an `AssertionError` naming it after `RUN_WAIT_S`."""
    deadline = time.monotonic() + RUN_WAIT_S
    runs = tables.runs
    status = None
    while time.monotonic() < deadline:
        async with engine.connect() as conn:
            status = (await conn.execute(select(runs.c.status).where(runs.c.run_id == run_id))).scalar_one()
        if RunStatus(status) in TERMINAL_RUN_STATUSES:
            return
        await asyncio.sleep(POLL_S)
    raise AssertionError(f"run {run_id} is still {status} after {RUN_WAIT_S}s")


def _unwrapped(coro: Awaitable[T]) -> T:
    """`run_async(coro)`, with a lone `NotBuilt` raised inside a task group re-raised as itself (see
    `red_board.reference_kernel`)."""
    try:
        return run_async(coro)  # type: ignore[arg-type]
    except BaseException as error:
        lone = _lone_not_built(error)
        if lone is None or lone is error:
            raise
        found = lone
    raise found  # outside the `except`: the group it came in is not chained to it


def _lone_not_built(error: BaseException) -> NotBuilt | None:
    """The `NotBuilt` a chain of one-member exception groups holds, or ``None``. A group is told by its
    `exceptions` tuple, which Python 3.11's `BaseExceptionGroup` and 3.10's `exceptiongroup` backport (anyio's) both
    have."""
    while not isinstance(error, NotBuilt):
        members = getattr(error, "exceptions", None)
        if not (type(error).__name__.endswith("ExceptionGroup") and isinstance(members, tuple) and len(members) == 1):
            return None
        error = members[0]
    return error



SCRIPTED_WIRE = "anthropic"
"""The one wire the assistant scenarios script (the census transports in this harness and `testing/conformance`)."""


def cross_wire_links(client: Any) -> dict[str, tuple[str, ...]]:
    """Per chat role of `client`, the links of its fallback chain on another wire than `SCRIPTED_WIRE` (the brain's GPT links on the
    gateway's OpenAI wire since the owner's order of 2026-11-18). Empty when there is none. A link whose provider the
    deploy file lacks is not counted: compose refuses it anyway (`model-unresolved`)."""
    providers = client.deploy.providers
    found: dict[str, tuple[str, ...]] = {}
    for name, role in client.spec.models.items():
        if name == "embedding":  # Never a chat wire, and it has no chain (validation._embedding_role)
            continue
        other = tuple(ref for ref in role.fallback
                      if (provider := providers.get(ref.partition(":")[0])) is not None and provider.wire != SCRIPTED_WIRE)
        if other:
            found[name] = other
    return found


def _scripted_wire_chains(client: Any) -> Any:
    """`client` without the fallback links the scenarios cannot script (`cross_wire_links`); its links on the scripted wire stay, so a
    same-wire chain is still exercised (review of 2026-11-19, finding 4).

    The scripted provider speaks the anthropic wire only, and the scenarios were measured with that (A1's cut run: "'s attempts
    on the model, no fallback" on a client without a chain; its switch scenario sets its own fallback, `run_transport(fallback=True)`),
    as the scenarios already set their own window, limits and rows here. A client with no cross-wire link is returned as it is: the
    same spec, so the same hash. The kit says it ran without them (`conformance/plugin.py`, the terminal summary), and the chain
    across the two wires is the gateway's tests' (tests/kernel/gateway/test_retry_fallback.py, "the brain's fallback chain")."""
    dropped = cross_wire_links(client)
    if not dropped:
        return client
    raw = client.spec.model_dump(mode="json")
    for name, refs in dropped.items():
        raw["models"][name]["fallback"] = [ref for ref in raw["models"][name]["fallback"] if ref not in refs]
    return replace(client, spec=AgentSpec.model_validate(raw))
