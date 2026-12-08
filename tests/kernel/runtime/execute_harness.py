"""The execute tests' harness (T02.32; runtime-hosts.md section 6 T02.32, A5 and A6): one test's deployment, wired
in the order bootstrap (02.42) wires it, the census transport taught to stream tool calls, and reads of what a run
stored.

- `Rig` is one test's deployment: a client of its own (so a claim meets only this test's runs in the shared
  schema), the census, the probe the tools see as their client deps, the clock runtime and budget share, the
  recording emit and the recording delta channel. `Rig.wired(engine)` builds budget, then compose, then runtime,
  and breaks the cycle between them as bootstrap does (see `Rig.wired`); `Rig.execute` starts, claims and
  executes one run on its own loop.
- `StreamCensus` is the census transport (`agentogami.testing.census.models`) on the anthropic wire, answering
  every request with a stream of the turn the test scripted: a thinking block, a text block and tool-use blocks
  whose JSON arguments arrive in pieces, then the stop reason and the usage. The shared census streams text only
  (02.56 owns its growth, as `compose_harness.ToolCallCensus` says); the event shapes are the Messages API's.
- `RecordingDeltas` is events' `DeltaChannel` with a record of each call runtime makes on it.
- `CountingBudget` is budget's `Budget` with a record of the units that counted tool calls and of the calls it
  checked for progress; with `fail`, the frontier unit's flush raises after the count. `CrashAfterFrontier`
  wraps runtime's units so the worker "dies" right after the frontier unit commits (A6, in process).

Every async step runs through `RuntimeDb.run` on its own loop with an engine made for it (rule 5).
"""

from __future__ import annotations

import json
import sys
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any

import httpx
from runtime_harness import (
    CORE_RELEASE,
    CURRENCY,
    DEADLINE,
    POLICY_REVISION,
    Clock,
    Ports,
    RecordingEmit,
    RecordingRejector,
    RuntimeDb,
    make_runtime,
    new_id,
    principal,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

_COMPOSE_TESTS = str(Path(__file__).resolve().parents[1] / "compose")
if _COMPOSE_TESTS not in sys.path:
    sys.path.insert(0, _COMPOSE_TESTS)

from compose_harness import AGENT_YAML, DEV_YAML, dev_secrets, fixed_ceiling  # noqa: E402
from pydantic_ai import ModelMessagesTypeAdapter  # noqa: E402
from pydantic_ai.messages import ModelMessage  # noqa: E402

from agentogami.contracts import (  # noqa: E402
    AgentAssembler,
    AgentSpec,
    ArtifactStore,
    Limits,
    Principal,
    PreparedAction,
    RunResult,
    RunScope,
    Scope,
)
from agentogami.kernel.budget import (  # noqa: E402
    Budget,
    Counted,
    ProgressCall,
    ProgressNotice,
    ProgressOk,
    ProgressStop,
    Refused,
)
from agentogami.kernel.compose import Composer, DeploySpec, load_agent_spec, load_deploy  # noqa: E402
from agentogami.kernel.compose.load import read_yaml  # noqa: E402
from agentogami.kernel.context.tail import VolatileState  # noqa: E402
from agentogami.kernel.dispatch import DispatchObserver  # noqa: E402
from agentogami.kernel.dispatch.pending_actions import PendingActions  # noqa: E402
from agentogami.kernel.events.deltas import Delta, DeltaChannel, DeltaKind  # noqa: E402
from agentogami.kernel.runtime import AgentCheck, RootScope, RunLease, Runtime  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.census.models import CensusTransport, SentRequest  # noqa: E402
from agentogami.hosts.requirements import act_requirements  # noqa: E402

LIMITS = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=10, spend=5_000_000)
LOOK = "probe.look"
RETRY = "probe.retry"
BLOCKED = "probe.blocked"
POLL = "probe.poll"
DEFER = "probe.defer"
PROBE_TOOLS = ("runtime_probe_tools",)

_HALT = (
    "Stopped probe.look: the same call with identical arguments returned the same result 4 times in a row. "
    "Stop repeating it unchanged; use the result already provided or change strategy."
)
NO_PROGRESS_HALT = json.dumps(
    {
        "error": _HALT,
        "guardrail": {
            "action": "halt", "code": "identical_call_streak_halt", "message": _HALT, "tool_name": LOOK, "count": 4,
            # sha256 of the canonical args, `{"key":"same"}`: the args only as a hash.
            "signature": {
                "tool_name": LOOK, "args_hash": "8e35538c9393ed452adcd32c2cd313a78cae3cba8f0ff6ba7a8a429160d4be18",
            },
        },
    },
    ensure_ascii=False,
)
"""What the model reads for the 5th `probe.look` call with key `same` that the no-progress guard stopped:
Hermes's synthetic tool result (`agent/tool_guardrails.py:toolguard_synthetic_result` L564-566), written out here."""


def spec(tools: tuple[str, ...] = PROBE_TOOLS, profile: str | None = None) -> AgentSpec:
    """The assist example, its tools the modules `tools` names (the probes, `runtime_probe_tools`, unless given), under
    `profile` if given (02.35 runs a write tool's module under `act`)."""
    raw = load_agent_spec(AGENT_YAML).model_dump(mode="json")
    raw.update(name="runtime-probe", tools={"modules": list(tools)})
    if profile is not None:
        raw["profile"] = profile
    return AgentSpec.model_validate(raw)


def deploy_file(window: int | None = None) -> DeploySpec:
    """The example's `deploy/dev.yaml`; with `window`, every model on it has that context window (02.53's runtime
    test: a request that cannot fit a small window, rather than a 4 MB one that cannot fit the file's 1,000,000)."""
    if window is None:
        return load_deploy(DEV_YAML)
    raw = read_yaml(DEV_YAML)
    for provider in raw["providers"].values():
        for model in provider["models"].values():
            model["window"] = window
    return DeploySpec.model_validate(raw)


# --------------------------------------------------------------------------------------------
# The census: streamed turns on the anthropic wire
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    """A tool call in a scripted turn; its ID is `toolu_<request>_<n>` unless given."""

    name: str
    args: dict[str, Any] = field(default_factory=dict)
    id: str | None = None


@dataclass(frozen=True)
class Turn:
    """One streamed assistant turn: a thinking block, a text block and tool-use blocks, each only when given, in
    that order (so their part indexes are 0, 1, 2, ...). Text and arguments arrive in `chunk_chars` pieces.

    `stop` is the stop reason (`tool_use` with calls, else `end_turn`, unless given: `max_tokens` is a turn cut at
    its output limit, 02.52b)."""

    text: str = ""
    calls: tuple[Call, ...] = ()
    thinking: str = ""
    input_tokens: int = 100
    output_tokens: int = 20
    chunk_chars: int = 8
    stop: str | None = None
    # The Messages API's cache counts in `message_start` (cache audit gap 4): the SDK adds both to `input_tokens`.
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # P42 / a stream that opened and stalled. After this many text deltas the body fails with httpx's
    # `ReadTimeout`, as the client's read timeout ends a stalled upstream (P25, live gate 11); `None`: no stall.
    stalls_after: int | None = None

    def stop_reason(self) -> str:
        if self.stop is not None:
            return self.stop
        return "tool_use" if self.calls else "end_turn"


Script = Turn | Callable[[SentRequest], Awaitable[Turn]]
"""A turn, or an async callable that sees the request first (what is committed when it is sent) and returns one."""


def _event(name: str, payload: dict[str, Any]) -> bytes:
    return f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode()


def _pieces(value: str, size: int) -> list[str]:
    return [value[i : i + size] for i in range(0, len(value), size)] or [""]


class StreamCensus(CensusTransport):
    """The census transport on the anthropic wire, answering each request with the next scripted `Turn` as a
    stream (see the module docstring). A request that is not streamed fails: runtime streams every request, and
    the gateway streams its cut-off retries too (02.52b). When the script runs out the request is recorded and
    fails, as the census's does."""

    
    # hermes-agent@0a374d167 tests/fakes/fake_llm_provider.py:_handler_for.Handler._respond L327-353), with the
    # Messages API's thinking and tool-use blocks (`input_json_delta` pieces) beside the text block.
    def __init__(self, turns: Iterable[Script]) -> None:
        super().__init__("anthropic", [])
        self._turns: deque[Script] = deque(turns)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        sent = SentRequest(
            method=request.method,
            url=str(request.url),
            headers=tuple((key.decode("latin-1").lower(), value.decode("latin-1")) for key, value in request.headers.raw),
            body=body,
        )
        self.requests.append(sent)
        index = len(self.requests) - 1
        if not self._turns:
            raise AssertionError(f"census exhausted: the transport has no scripted turn for request {index}")
        script = self._turns.popleft()
        turn = script if isinstance(script, Turn) else await script(sent)
        parsed = json.loads(body)
        if parsed.get("stream") is not True:
            raise AssertionError(f"census: request {index} is not streamed")
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_stream(turn, str(parsed.get("model")), index),
            request=request,
        )

    def bodies(self) -> list[dict[str, Any]]:
        """Each request's JSON body, in order."""
        return [json.loads(sent.body) for sent in self.requests]


async def _stream(turn: Turn, model: str, index: int) -> AsyncIterator[bytes]:
    yield _event("message_start", {"type": "message_start", "message": {
        "id": f"msg_census_{index}", "type": "message", "role": "assistant", "model": model, "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {
            "input_tokens": turn.input_tokens, "output_tokens": 1,
            **({"cache_read_input_tokens": turn.cache_read_tokens} if turn.cache_read_tokens else {}),
            **({"cache_creation_input_tokens": turn.cache_write_tokens} if turn.cache_write_tokens else {}),
        },
    }})
    block = 0
    if turn.thinking:
        yield _event("content_block_start", {"type": "content_block_start", "index": block,
                                             "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
        for piece in _pieces(turn.thinking, turn.chunk_chars):
            yield _event("content_block_delta", {"type": "content_block_delta", "index": block,
                                                 "delta": {"type": "thinking_delta", "thinking": piece}})
        yield _event("content_block_delta", {"type": "content_block_delta", "index": block,
                                             "delta": {"type": "signature_delta", "signature": "census-signature"}})
        yield _event("content_block_stop", {"type": "content_block_stop", "index": block})
        block += 1
    if turn.text:
        yield _event("content_block_start", {"type": "content_block_start", "index": block,
                                             "content_block": {"type": "text", "text": ""}})
        for number, piece in enumerate(_pieces(turn.text, turn.chunk_chars)):
            if turn.stalls_after is not None and number == turn.stalls_after:
                raise httpx.ReadTimeout("timed out")
            yield _event("content_block_delta", {"type": "content_block_delta", "index": block,
                                                 "delta": {"type": "text_delta", "text": piece}})
        yield _event("content_block_stop", {"type": "content_block_stop", "index": block})
        block += 1
    for number, call in enumerate(turn.calls):
        call_id = call.id if call.id is not None else f"toolu_{index}_{number}"
        yield _event("content_block_start", {"type": "content_block_start", "index": block, "content_block": {
            "type": "tool_use", "id": call_id, "name": call.name, "input": {},
        }})
        for piece in _pieces(json.dumps(call.args), turn.chunk_chars):
            yield _event("content_block_delta", {"type": "content_block_delta", "index": block,
                                                 "delta": {"type": "input_json_delta", "partial_json": piece}})
        yield _event("content_block_stop", {"type": "content_block_stop", "index": block})
        block += 1
    yield _event("message_delta", {"type": "message_delta",
                                   "delta": {"stop_reason": turn.stop_reason(), "stop_sequence": None},
                                   "usage": {"output_tokens": turn.output_tokens}})
    yield _event("message_stop", {"type": "message_stop"})


# --------------------------------------------------------------------------------------------
# The ports a test hands the deployment
# --------------------------------------------------------------------------------------------


@dataclass
class Probe:
    """The client deps `runtime_probe_tools` receive. `on_look(prepared) -> str` answers `probe.look` (`seen
    <key>` without one); `looked` records each call a probe tool ran, as (tool call ID, key); `seen` is what a
    test's `on_look` recorded; `engine` is the test's engine, for an `on_look` that reads the store."""

    on_look: Callable[[PreparedAction], Awaitable[str]] | None = None
    looked: list[tuple[str, str]] = field(default_factory=list)
    seen: list[Any] = field(default_factory=list)
    engine: AsyncEngine | None = None


class FixedRootScope:
    """policy's `root_scope` port (02.82): the same scope for every start, with `allowed_tools`, `limits` and
    `deadline`."""

    def __init__(self, allowed_tools: Iterable[str], limits: Limits, deadline: datetime = DEADLINE) -> None:
        self.scope = RunScope(allowed_tools=frozenset(allowed_tools), limits=limits, depth=0, deadline=deadline)

    async def __call__(
        self, uow: SqlUnitOfWork, principal: Principal, now: Any, *, mode: str = "work",
    ) -> tuple[RunScope, int]:
        return self.scope, POLICY_REVISION


class RecordingDeltas(DeltaChannel):
    """events' `DeltaChannel`, with a record of each call runtime makes: `calls` holds ("publish", run, delta),
    ("end_part", run, kind, index), ("end", run) and ("abandon", run) in order.
    `ended()` records normal execution finalizers; abandonment discards rather than flushes."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[Any, ...]] = []

    def publish(self, run_id: str, delta: Delta, *, owner: tuple[int, str] | None = None) -> None:
        self.calls.append(("publish", run_id, delta))
        super().publish(run_id, delta, owner=owner)

    def end_part(
        self, run_id: str, kind: DeltaKind, index: int, *, owner: tuple[int, str] | None = None
    ) -> None:
        self.calls.append(("end_part", run_id, kind, index))
        super().end_part(run_id, kind, index, owner=owner)

    def end(self, run_id: str, *, owner: tuple[int, str] | None = None, flush: bool = True) -> None:
        self.calls.append(("end" if flush else "abandon", run_id))
        super().end(run_id, owner=owner, flush=flush)

    def ended(self) -> list[str]:
        return [call[1] for call in self.calls if call[0] == "end"]


class SimulatedCrash(BaseException):
    """The worker's process dies right after the frontier unit commits (A6, in process). A `BaseException`, as a
    dead process runs no handler: `execute` never ends the run `failed` for it (02.33), it is left to the scanner
    (02.35)."""


class CountingBudget(Budget):
    """budget's `Budget`, marking each unit that counted tool calls (only the frontier does), and, with `fail`,
    registering a `before_commit` hook there that raises: the unit's flush fails after the count.
    `progress_checked` is each call `check_progress` was asked about, as its `key` argument (its tool's name
    without one)."""

    def __init__(self, *args: Any, fail: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fail = fail
        self.counted: list[SqlUnitOfWork] = []
        self.progress_checked: list[str] = []

    async def check_progress(
        self, uow: SqlUnitOfWork, fence: Any, call: ProgressCall, *, segment_id: str | None = None
    ) -> ProgressOk | ProgressNotice | ProgressStop:
        self.progress_checked.append(str(call.args.get("key", call.tool)))
        return await super().check_progress(uow, fence, call, segment_id=segment_id)

    async def count_tool_calls(self, uow: SqlUnitOfWork, run_id: str, n: int) -> Counted | Refused:
        decision = await super().count_tool_calls(uow, run_id, n)
        self.counted.append(uow)
        if self.fail:

            async def fault() -> None:
                raise RuntimeError("injected: the frontier unit's flush fails after the count")

            uow.before_commit(fault)
        return decision


class CrashAfterFrontier:
    """The units, with a crash right after the commit of the unit that counted tool calls (`CountingBudget`
    marks it): its `__aexit__` commits, then raises `SimulatedCrash`, so nothing after the frontier runs."""

    def __init__(self, units: SqlUnitOfWorkFactory, budget: CountingBudget) -> None:
        self._units = units
        self._budget = budget

    def __call__(self, scope: Scope) -> _CrashingUnit:
        return _CrashingUnit(self._units(scope), self._budget)


class _CrashingUnit:
    def __init__(self, uow: SqlUnitOfWork, budget: CountingBudget) -> None:
        self._uow = uow
        self._budget = budget

    async def __aenter__(self) -> SqlUnitOfWork:
        return await self._uow.__aenter__()

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> bool | None:
        result = await self._uow.__aexit__(exc_type, exc, tb)
        if exc is None and any(each is self._uow for each in self._budget.counted):
            raise SimulatedCrash("the worker died right after the frontier committed")
        return result


# --------------------------------------------------------------------------------------------
# One test's deployment
# --------------------------------------------------------------------------------------------


@dataclass
class Outcome:
    """A run `Rig.execute` started, claimed and executed: its lease, and the error `execute` raised, if any."""

    lease: RunLease
    error: BaseException | None


async def claim_child(runtime: Runtime, parent_lease: RunLease, input: str) -> RunLease:
    """Admit a real child through 04.60's trusted fixture port, then claim it.

    Reuse test_child_spec's fixture: the production snapshot resolver still
    validates the pinned spec and start_child enforces the stored parent fence.
    Production compositions continue to leave delegation disabled.
    """
    from agentogami.contracts import AuthorizedAction, RunDeps, RunIdentity
    from agentogami.kernel.compose.run_specs import resolve_run_spec
    from agentogami.kernel.dispatch.prepare import prepare
    from agentogami.kernel.runtime.stop import RunStop
    from agentogami.kernel.budget.children import ChildAdmission
    from test_child_admission import DECLARATION

    async with runtime._units(parent_lease.scope) as uow:
        parent = await uow.runs.get(parent_lease.run_id)
    ref = runtime._spec_ref
    deps = RunDeps(identity=RunIdentity(principal=parent.principal, acting_as=None,
        session_id=parent.session_id, run_id=parent.run_id, segment_id=parent_lease.segment_id,
        root_run_id=parent.root_run_id, parent_run_id=parent.parent_run_id,
        policy_revision=parent.policy_revision, generation=parent_lease.generation),
        scope=parent.scope, stop=RunStop())
    # 04.61 keeps ten percent of the original allowance for the parent.
    scope = parent.scope.model_copy(update={"depth": parent.scope.depth + 1,
        "limits": parent.scope.limits.model_copy(update={"spend": parent.scope.limits.spend * 9 // 10})})
    prepared = prepare(deps.identity, DECLARATION, tool_call_id="fixture-child",
        args={"spec_ref": ref.model_dump(mode="json"), "input": input})
    action = AuthorizedAction(prepared=prepared, approval_id=None, reservation_id=None,
        idempotency_key=prepared.op_id, generation=parent_lease.generation)

    async def trusted(uow, stored_parent, identity, authorized, requested):
        assert stored_parent == parent and identity == deps
        assert authorized == action and requested == ref
        return ChildAdmission(scope, 1)

    runtime._run_spec_resolver = resolve_run_spec
    runtime._child_authorize = trusted
    child_id = await runtime.start_child(deps, action, ref, input, scope)
    [lease] = await runtime.claim("fixture-child-worker", 1)
    assert lease.run_id == child_id and child_id != parent.run_id
    async with runtime._units(lease.scope) as uow:
        child = await uow.runs.get(child_id)
    assert child.parent_run_id == parent.run_id and child.root_run_id == parent.root_run_id
    assert child.principal == parent.principal and child.scope == scope
    assert child.session_id == "child_" + child_id and child.session_id != parent.session_id
    return lease


@dataclass
class Rig:
    """One test's deployment (see the module docstring). `turns` are the census's script; `tools` the spec's tool
    modules, `scopes` the principal's scopes and `deadline` the root scope's (02.33's P4 runs another tool);
    `profile` the spec's profile, the example's unless given (02.35; 02.76's A2 runs take `act`), and `observer`
    dispatch's (02.76: the tool census). `window`, when given, is the context window of every model on the deploy
    file (`deploy_file`). `agent` and `deploy`, when given, replace the agent spec (`spec(tools, profile)`) and the
    deploy file (02.56: a main role with a fallback, and the deploy file with that model). `volatile`, when given,
    is the client's volatile port (compose's `volatile`, 02.97): the request tail adds its text to every model
    request (02.56 round 2). `status_block`, when given, is compose's switch for the status block (layer 8, 02.99);
    when not, the composer is built without it, at its default."""

    db: RuntimeDb
    turns: list[Script]
    allowed_tools: frozenset[str] = frozenset({LOOK})
    limits: Limits = LIMITS
    tools: tuple[str, ...] = PROBE_TOOLS
    scopes: frozenset[str] = frozenset({"tools.read"})
    deadline: datetime = DEADLINE
    profile: str | None = None
    window: int | None = None
    observer: DispatchObserver | None = None
    agent: AgentSpec | None = None
    deploy: DeploySpec | None = None
    volatile: VolatileState | None = None
    status_block: bool | None = None
    compaction_window: int | None = None
    root_scope: RootScope | None = None
    client_id: str = field(default_factory=lambda: new_id("client"))
    session_id: str = field(default_factory=lambda: new_id("session"))
    clock: Clock = field(default_factory=Clock)
    probe: Probe = field(default_factory=Probe)
    deltas: RecordingDeltas = field(default_factory=RecordingDeltas)
    emit: RecordingEmit = field(default_factory=RecordingEmit)
    rejector: RecordingRejector = field(default_factory=RecordingRejector)
    census: StreamCensus = field(init=False)
    budget: Budget | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.census = StreamCensus(self.turns)

    def principal(self) -> Principal:
        """The rig's principal: subject `u1` of tenant `t1` in the rig's client, with the rig's scopes."""
        return principal(client_id=self.client_id, scopes=self.scopes)

    async def wired(
        self,
        engine: AsyncEngine,
        http_client: httpx.AsyncClient,
        *,
        budget_type: type[Budget] = Budget,
        budget_kwargs: dict[str, Any] | None = None,
        crash_after_frontier: bool = False,
        assembler: Callable[[AgentAssembler], AgentAssembler] | None = None,
        artifacts: ArtifactStore | None = None,
        agent_check: AgentCheck | None = None,
        authority: Any = None,
        execution: Any = None,
        execute_tools: Any = None,
    ) -> Runtime:
        """The deployment on `engine`, in bootstrap's order (02.42 follows it):

        1. budget, whose `fence` is runtime's `fence` looked up when budget calls it (a closure over the
           runtime made in step 3): `Budget(fence=...)` needs the runtime, which needs the composer, which
           needs the budget, and the closure breaks that cycle with no new method on either side;
        2. compose, with the budget;
        3. runtime, with the composer as its `assembler`, `composer.check` as its `agent_check`, and
           `composer.polling_tools` and `composer.end_run` as its `polling_tools` and `run_end` (02.33).

        Runtime and budget take the one clock. `assembler` wraps the composer (a test that swaps the agent);
        `agent_check` replaces `composer.check` (a test of runtime's own check of the run); `crash_after_frontier`
        wraps runtime's units (needs a `CountingBudget`); `artifacts` is the store the composer's spill (02.75)
        writes a large result to, with the same closure over runtime's fence."""
        self.probe.engine = engine
        units = SqlUnitOfWorkFactory(engine)
        runtime: Runtime | None = None

        async def fence(uow: SqlUnitOfWork, run_fence: Any) -> Any:
            assert runtime is not None, "budget fenced before bootstrap built the runtime"
            return await runtime.fence(uow, run_fence)

        async def progress_resume(*args):
            assert runtime is not None
            return await runtime._resume_progress(*args)

        budget = budget_type(emit=self.emit, fence=fence, clock=self.clock, **(budget_kwargs or {}))
        self.budget = budget
        composer = Composer(
            client_id=self.client_id, deploy=deploy_file(self.window) if self.deploy is None else self.deploy,
            units=units, budget=budget, secrets=dev_secrets(), ceiling=fixed_ceiling(sorted(self.allowed_tools)),
            client_deps=self.probe, http_client=http_client, artifacts=artifacts,
            fence=fence, clock=self.clock, volatile=self.volatile, observer=self.observer,
            _progress_resume=progress_resume,
            authority=authority, execution=execution,
            act_requirements=act_requirements(),
            **({} if self.status_block is None else {"status_block": self.status_block}),
            **({} if self.compaction_window is None else {"_compaction_window": self.compaction_window}),
        )
        spec_ref = await composer.register(spec(self.tools, self.profile) if self.agent is None else self.agent)
        runtime_units: Any = units
        if crash_after_frontier:
            assert isinstance(budget, CountingBudget)
            runtime_units = CrashAfterFrontier(units, budget)
        runtime = Runtime(
            units=runtime_units, spec_ref=spec_ref, core_release=CORE_RELEASE,
            root_scope=self.root_scope or FixedRootScope(self.allowed_tools, self.limits, self.deadline),
            reject_pending=self.rejector,
            currency=CURRENCY, emit=self.emit, clock=self.clock,
            assembler=composer if assembler is None else assembler(composer), budget=budget, deltas=self.deltas,
            agent_check=composer.check if agent_check is None else agent_check,
            polling_tools=composer.polling_tools, run_end=composer.end_run,
            execute_tools=composer.execute_tools if execute_tools is None else execute_tools,
            approval_binding=composer.approval_binding,
            _close_refused=PendingActions().close_refused,
            _render_attachments=composer._render_attachments,
        )
        return runtime

    async def start_and_execute(
        self,
        runtime: Runtime,
        input: str = "hello",
        *,
        before_execute: Callable[[RunLease], Awaitable[None]] | None = None,
        mode: str = "work",
    ) -> Outcome:
        """One run of the rig's principal in the rig's session: started, claimed by `worker-a`, executed."""
        await runtime.start(self.principal(), self.session_id, input, new_id("key"), mode=mode)
        [lease] = await runtime.claim("worker-a", 1)
        if before_execute is not None:
            await before_execute(lease)
        try:
            await runtime.execute(lease)
        except (Exception, SimulatedCrash) as error:  # the test reads it
            return Outcome(lease, error)
        return Outcome(lease, None)

    def execute(self, input: str = "hello", **wiring: Any) -> Outcome:
        """`start_and_execute` on a deployment of its own, on its own loop."""
        before_execute = wiring.pop("before_execute", None)
        mode = wiring.pop("mode", "work")

        async def go(engine: AsyncEngine) -> Outcome:
            async with httpx.AsyncClient(transport=self.census) as http_client:
                runtime = await self.wired(engine, http_client, **wiring)
                return await self.start_and_execute(runtime, input, before_execute=before_execute, mode=mode)

        return self.db.run(go)

    # --- reads of what a run stored ---

    def result(self, run_id: str) -> RunResult:
        """The run's `RunResult` (02.33), read by the rig's principal through a runtime of its own, as a host
        that never executes reads it."""
        return self.db.run(
            lambda engine: make_runtime(engine, Ports(), client_id=self.client_id).result(run_id, self.principal())
        )

    def messages(self, run_id: str) -> list[dict[str, Any]]:
        return self.db.rows("messages", "run_id = :r ORDER BY idx", {"r": run_id})

    def stored(self, run_id: str) -> list[ModelMessage]:
        """The run's stored messages, decoded as the SDK's (contracts `MessageRow`'s reload)."""
        payloads = [row["payload"] for row in self.messages(run_id)]
        return list(ModelMessagesTypeAdapter.validate_json(json.dumps(payloads).encode()))

    def tool_calls(self, run_id: str) -> list[dict[str, Any]]:
        return self.db.rows("message_tool_calls", "run_id = :r ORDER BY message_idx, tool_call_id", {"r": run_id})

    def counted(self, run_id: str) -> int:
        [row] = self.db.rows("budget_scopes", "key = :r", {"r": run_id})
        return int(row["tool_calls"])

    def events(self, run_id: str) -> list[dict[str, Any]]:
        return self.db.events(run_id)


async def committed(engine: AsyncEngine, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """What another connection sees committed now: the rows `sql` returns, as dicts."""
    async with engine.connect() as conn:
        result = await conn.execute(text(sql), params)
        rows = [dict(row._mapping) for row in result.all()]
        await conn.rollback()
    return rows
