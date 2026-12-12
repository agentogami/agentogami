"""T02.73: the before-call audit and the denial count (work item 02.73; spec 02 dispatch-policy §4 "Read audit",
"Denial count" and `outbox_events`, §5 row 02.73, §6 T02.73, §10; design §7.3 step 7 READ column (L644), §7.6
L727-729, §7.1 L560 and L574-577; I9).

- `test_before_call_audit_commits_first`: a READ declared `audit: before_call` commits its `ReadAudit` (no outcome
  yet) as one `tool.audited` event in a fenced unit of its own, after admission and before the token and the call,
  and queues none for runtime's checkpoint. A kill after that commit leaves the audit and no result; a stale worker
  writes no audit and runs nothing; a paid read whose audit unit fails runs nothing and its hold settles at 0.
  Compose builds the writer (`dispatch.audit_unit.FencedAudit`) from its units and the host's run fence.
- `test_denial_hides_policy_internals`: every Deny `policy.evaluate` can return, and every denial dispatch makes
  itself, reaches the model as one fixed sentence: no scope, role, approval rule, rule text or pattern, and no tool
  of the run's list. Only policy's own denials count, `APPROVAL_NOT_ADMITTED` aside (spec 02 §10).
- `test_third_denial_stops_run`: runtime-level. The third policy denial stops the run (`limit_reached(denials)`, no
  further model request); each counted denial is a `tool.denied` event (`ToolDenial`) that commits with the count in
  runtime's checkpoint; a resumed run whose count is 2 stops at its first denial.
- `test_run_claimed_at_denial_limit_stops_without_request` (the review's I-1): a run claimed with its count already
  at the limit ends `limit_reached(denials)` before any model request.
- `test_failed_checkpoint_keeps_denial_count_with_its_events` (the review's M-1): the checkpoint clears the queued
  denials only after its unit commits, so a failed checkpoint leaves the stored count and `tool.denied` events equal.

The dispatch-level Postgres test uses the budget tests' harness (a schema migrated to head, a seeded run) with
runtime's real run fence (`Runtime.fence`); the runtime-level one runtime's execute harness (`execute_harness.Rig`:
the real `Composer`, budget and runtime, and the census transport). Offline: 00.6's scripted model.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic_ai import Agent, AgentRunResult, RunContext, Tool
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.toolsets import FunctionToolset
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

_KERNEL_TESTS = Path(__file__).resolve().parents[1]
for _folder in ("budget", "runtime", "compose"):
    if str(_KERNEL_TESTS / _folder) not in sys.path:
        sys.path.insert(0, str(_KERNEL_TESTS / _folder))

import runtime_probe_tools  # noqa: E402,F401 - compose imports `tools.modules` by path; it must be in sys.modules
from budget_harness import CURRENCY, NOW, BudgetDb, SeededRun, make_budget, migrated_budget_db  # noqa: E402
from budget_harness import RecordingEmit as BudgetEmit  # noqa: E402
from compose_harness import AGENT_YAML, DEV_YAML, EXAMPLE, dev_secrets, fixed_ceiling, tools_on_path  # noqa: E402
from execute_harness import BLOCKED, LIMITS, LOOK, Call, Rig, Turn, committed  # noqa: E402
from runtime_harness import Ports, RecordingEmit, RuntimeDb, make_runtime, migrated_runtime_db  # noqa: E402

import agentogami.kernel.dispatch.capability as capability  # noqa: E402
from agentogami.adapters.artifacts import FilesystemArtifactStore  # noqa: E402
from agentogami.contracts import (  # noqa: E402
    ApprovalAlways,
    ApprovalNever,
    ApprovalWhen,
    AuditMode,
    Conflict,
    ConflictKind,
    EffectClass,
    EventDraft,
    EventType,
    LimitReason,
    Limits,
    PolicyApprovalSpec,
    PolicySpec,
    Principal,
    ReadAudit,
    ReviewersSpec,
    RunDeps,
    RunFence,
    RunIdentity,
    RunScope,
    RunStatus,
    StaleGeneration,
    ToolCost,
    ToolSpec,
)
from agentogami.kernel.compose import Composer, load_agent_spec, load_deploy  # noqa: E402
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry, prepare  # noqa: E402
from agentogami.kernel.dispatch.audit_unit import FencedAudit  # noqa: E402
from agentogami.kernel.runtime import RunLease  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, artifact_names  # noqa: E402
from agentogami.testing.census import Minted, Ran, ToolCensus  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402
from agentogami.testing.fakes.model import ScriptedModel  # noqa: E402

DEADLINE = datetime(2030, 1, 1, tzinfo=timezone.utc)
PER_CALL = 1_500

# The fixed sentences a denial can read (policy `evaluation.py`, dispatch `capability.py`), written out here.
NOT_AVAILABLE = "This tool is not available in this run."
NOT_ALLOWED = "This account is not allowed to use this tool. Ask the account owner or the operator for access if it is needed."
NOT_AUTHORIZED = "This call could not be authorized."
NOT_ADMITTED = "This call needs an approval, which this assistant cannot ask for."
CANNOT_RUN = "This tool cannot run in this assistant."

# What policy knows and the model must never read (design §7.6 L727-729): a scope, a role (the ceiling), an
# approval rule's reviewers, an error's text and the pattern it names, and a tool of the run's list it did not call.
SECRET_SCOPE = "crm.secret-ledger"
ADMIN_ROLE = "breakglass-admin"
REVIEW_ROLE = "finance-approvers"
LISTED_TOOL = "internal.ops-console"
RULE_TEXT = "rule R-417 matched pattern ^DROP TABLE"
INTERNALS = (SECRET_SCOPE, "crm.read", ADMIN_ROLE, REVIEW_ROLE, LISTED_TOOL, "R-417", "DROP TABLE", "RuntimeError")
POLICY = PolicySpec(
    roles={ADMIN_ROLE: (SECRET_SCOPE,)},
    approvals={"reviewed": PolicyApprovalSpec(reviewers=ReviewersSpec(role=REVIEW_ROLE))},
    max_policy_denials=3,
)


# --------------------------------------------------------------------------------------------
# The run's deps, READ tools and the agent compose builds (02.90): the kernel capability first, its guard on
# the toolset.
# --------------------------------------------------------------------------------------------


class _Stop:
    """A `StopSignal`, as runtime places it in the run's deps (02.32)."""

    def __init__(self) -> None:
        self._reason: str | None = None

    def is_set(self) -> bool:
        return self._reason is not None

    def reason(self) -> str | None:
        return self._reason

    def set(self, reason: str) -> None:
        self._reason = reason


def _identity() -> RunIdentity:
    """A run no database knows: for the tests with no unit of work."""
    principal = Principal(client_id="acme", tenant_id="acme", subject_id="user-1", kind="user", scopes={"crm.read"})
    return RunIdentity(
        principal=principal, acting_as=None, session_id="session-1", run_id="run-1", segment_id="segment-1",
        root_run_id="run-1", parent_run_id=None, policy_revision=1, generation=7,
    )


def _seeded(run: SeededRun) -> RunIdentity:
    """The seeded run's identity as runtime builds it, its principal holding the tools' scope."""
    identity = run.identity
    return identity.model_copy(update={"principal": identity.principal.model_copy(update={"scopes": {"crm.read"}})})


def _deps(identity: RunIdentity, *tools: str, denials: int = 3) -> RunDeps:
    limits = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=denials, spend=10_000_000)
    scope = RunScope(allowed_tools=set(tools), limits=limits, depth=0, deadline=DEADLINE)
    return RunDeps(identity=identity, scope=scope, stop=_Stop())


class _Query(BaseModel):
    q: str


def _spec(name: str, **changes: Any) -> ToolSpec:
    fields: dict[str, Any] = dict(
        name=name, version="1", input_model=_Query, effect=EffectClass.READ, scopes=["crm.read"],
        approval=ApprovalNever(),
    )
    return ToolSpec(**{**fields, **changes})


Body = Callable[[str], Awaitable[Any]]


async def _found(q: str) -> str:
    return f"found {q}"


@dataclass
class _Built:
    census: ToolCensus
    kernel: KernelToolCapability
    agent: Agent[Any, Any]

    def run(self, deps: RunDeps | None) -> AgentRunResult[Any]:
        return asyncio.run(asyncio.wait_for(self.agent.run("hi", deps=deps), timeout=10))


def _build(script: Sequence[Any], bodies: Mapping[str, Body], specs: Sequence[ToolSpec], **keywords: Any) -> _Built:
    """One tool per entry of `bodies`, `name(q: str)`, each reporting its run to the census; each of `specs`
    registered for its tool. A tool with no spec is in the toolset and not in the registry. `keywords` are the
    kernel's."""
    census = ToolCensus()
    registry = ToolRegistry()
    kernel = KernelToolCapability(registry, observer=census, **keywords)

    def tool(name: str, body: Body) -> Tool[Any]:
        async def run(ctx: RunContext[Any], q: str) -> Any:
            census.ran(name, ctx)
            return await body(q)

        return Tool(run, name=name, max_retries=1)

    tools = {name: tool(name, body) for name, body in bodies.items()}
    for spec in specs:
        registry.register(spec, tools[spec.name].function)
    agent = Agent(ScriptedModel(list(script)), toolsets=[kernel.guard(FunctionToolset(list(tools.values())))],
                  capabilities=[kernel], end_strategy="early")
    return _Built(census, kernel, agent)


def _respond(*names: str) -> ModelResponse:
    """One step: a call of each tool, `call-<name>`."""
    return ModelResponse(parts=[ToolCallPart(name, {"q": "x"}, tool_call_id=f"call-{name}") for name in names])


def _returns(messages: Sequence[ModelMessage]) -> dict[str, Any]:
    return {
        part.tool_call_id: part.content
        for m in messages if isinstance(m, ModelRequest) for part in m.parts if isinstance(part, ToolReturnPart)
    }


def _error(text: str) -> str:
    return json.dumps({"error": text}, ensure_ascii=False)


def _skipped(name: str, reason: str) -> str:
    """The stop result (02.74: Hermes `_append_skipped_tool_results`' text, with the stop's reason)."""
    return _error(f"Tool execution cancelled — {name} was skipped: the run stopped ({reason})")


# --------------------------------------------------------------------------------------------
# No policy internals (design §7.6 L727-729).
# --------------------------------------------------------------------------------------------


def _rule_fails(prepared: Any) -> bool:
    raise RuntimeError(RULE_TEXT)


def _rule_asks(prepared: Any) -> bool:
    return True


# (tool, its spec or None for a tool dispatch does not know, the sentence the model reads, counted). Every Deny
# `policy.evaluate` returns, then every denial dispatch makes itself before a call runs.
_DENIALS: list[tuple[str, ToolSpec | None, str, bool]] = [
    ("unlisted", _spec("unlisted"), NOT_AVAILABLE, True),  # outside the run's tools
    ("ledger", _spec("ledger", scopes=[SECRET_SCOPE]), NOT_ALLOWED, True),  # a scope the principal lacks
    ("ruled", _spec("ruled", approval=ApprovalWhen(predicate=_rule_fails)), NOT_AUTHORIZED, True),  # a policy error
    ("reviewed", _spec("reviewed"), NOT_ADMITTED, False),  # the spec's policy asks (stage 2: no Ask, §10)
    ("always", _spec("always", approval=ApprovalAlways()), NOT_ADMITTED, False),  # the tool's own rule asks
    ("asks", _spec("asks", approval=ApprovalWhen(predicate=_rule_asks)), NOT_ADMITTED, False),
    ("mystery", _spec("mystery", effect=EffectClass.UNKNOWN,
                      resolve_resource=lambda args, context: "legacy:unclassified"), NOT_ADMITTED, False),  
    ("nowhere", None, "Unknown tool: nowhere", False),  # no ToolSpec
    ("writes", _spec("writes", effect=EffectClass.WRITE_IDEMPOTENT), CANNOT_RUN, False),  # spec 03 admits writes
    ("paid", _spec("paid", cost=ToolCost(per_call=PER_CALL)), CANNOT_RUN, False),  # no budget to admit it
    ("audited", _spec("audited", audit=AuditMode.BEFORE_CALL), CANNOT_RUN, False),  # no unit to commit its audit
]


def test_denial_hides_policy_internals() -> None:
    """Design §7.6 L727-729: a denial reaches the model as a tool result with a reason and no policy internals.
    Each case is one call in a run of its own: the model reads `{"error": <one fixed sentence>}` and nothing the
    policy holds (a scope, a role, a reviewer role, the text of the error a rule raised, a tool of the run's list),
    no token is minted and nothing runs. Policy's denials count, `APPROVAL_NOT_ADMITTED` aside (spec 02 §10); a
    denial dispatch makes itself does not. The same holds for a run without its deps and a call the run's stop
    skips. Real stored-operation denials are covered by test_prepare_replay for every status."""
    listed = [LISTED_TOOL, *(name for name, _spec_, _text, _counted in _DENIALS if name != "unlisted")]
    for name, spec, sentence, counted in _DENIALS:
        deps = _deps(_identity(), *listed)
        built = _build([_respond(name), "done"], {name: _found}, [spec] if spec is not None else [], policy=POLICY)
        shown = _returns(built.run(deps).all_messages())[f"call-{name}"]
        assert shown == _error(sentence), name
        assert not [internal for internal in INTERNALS if internal in shown], name
        assert built.census.of(Minted) == [], name
        assert deps.tally.denials == (1 if counted else 0), name

    # Dispatch's own: no deps and a run already stopped.
    def lookup() -> _Built:
        return _build([_respond("lookup"), "done"], {"lookup": _found}, [_spec("lookup")], policy=POLICY)

    built = lookup()
    assert _returns(built.run(None).all_messages()) == {"call-lookup": _error(NOT_AUTHORIZED)}
    deps, built = _deps(_identity(), "lookup"), lookup()
    deps.stop.set("denials")
    assert _returns(built.run(deps).all_messages()) == {"call-lookup": _skipped("lookup", "denials")}
    assert built.census.of(Minted) == [] and deps.tally.denials == 0


# --------------------------------------------------------------------------------------------
# The before-call audit (design §7.3 step 7, READ column, L644; I9).
# --------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def audit_db(pg_schema: PgSchema) -> Iterator[BudgetDb]:
    """A schema of its own for this module, migrated to head. Tests share it by using new runs."""
    yield from migrated_budget_db(pg_schema)


class _Killed(BaseException):
    """The worker dies while the call runs: nothing after it in the process runs (as `execute_harness`'s
    `SimulatedCrash`)."""


Fence = Callable[[SqlUnitOfWork, RunFence], Awaitable[Any]]


def _fenced_audit(engine: AsyncEngine, fence: Callable[[Fence], Fence] | None = None) -> FencedAudit:
    """The writer compose builds: state's units and runtime's run fence (its clock at the seeded runs' `NOW`,
    inside their lease). `fence` wraps the real fence."""
    real = make_runtime(engine, Ports()).fence
    return FencedAudit(units=SqlUnitOfWorkFactory(engine), fence=real if fence is None else fence(real))


def _fails_before_commit(real: Fence) -> Fence:
    """The real fence, then a `before_commit` hook that fails: the unit has queued the audit's event and rolls
    it back, as a worker killed before its commit leaves it."""

    async def fence(uow: SqlUnitOfWork, run_fence: RunFence) -> Any:
        found = await real(uow, run_fence)

        async def killed() -> None:
            raise RuntimeError("killed before the audit committed")

        uow.before_commit(killed)
        return found

    return fence


async def _audited(engine: AsyncEngine, run_id: str) -> list[dict[str, Any]]:
    """The run's `tool.audited` events another connection sees committed now."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT segment_id, payload FROM outbox_events WHERE run_id = :r AND type = 'tool.audited' ORDER BY seq"
            ),
            {"r": run_id},
        )
        found = [dict(row._mapping) for row in rows.all()]
        await conn.rollback()
    return found


@pytest.mark.postgres
def test_before_call_audit_commits_first(audit_db: BudgetDb, tmp_path: Path) -> None:
    """Design §7.3 step 7 (READ column): with `audit: before_call` the read's audit is committed in a fenced
    transaction before the call. Its `ReadAudit` has no outcome yet, and it is one `tool.audited` event in a unit
    of its own that runtime's run fence opens first (I9). The body sees it committed; nothing is queued for
    runtime's checkpoint, so it is never written twice.
    - A kill after that commit (the worker dies in the body) leaves the audit and no result.
    - A stale worker (the run moved on to generation 2) is refused at the fence (`StaleGeneration`): no audit, no
      token, nothing runs.
    - A paid read whose audit unit fails before it commits runs nothing, and its hold, admitted first, settles at
      0 (02.74's rule for a read admitted and never invoked).
    - Compose builds the writer from its units and the run fence the host gives; without the fence there is none."""
    spec = _spec("lookup", audit=AuditMode.BEFORE_CALL)

    # The kill.
    run = audit_db.seed_run()
    deps = _deps(_seeded(run), "lookup")
    digest = prepare(deps.identity, spec, tool_call_id="call-lookup", args={"q": "x"}).digest
    expected = ReadAudit(
        run_id=run.run_id, tool_call_id="call-lookup", tool="lookup", digest=digest, outcome=None, artifact_ref=None
    ).model_dump(mode="json")
    seen: list[list[dict[str, Any]]] = []

    async def killed(engine: AsyncEngine) -> _Built:
        async def body(q: str) -> str:
            seen.append(await _audited(engine, run.run_id))
            raise _Killed

        built = _build([_respond("lookup"), "done"], {"lookup": body}, [spec], audit=_fenced_audit(engine))
        with pytest.raises(_Killed):
            await asyncio.wait_for(built.agent.run("hi", deps=deps), 10)
        return built

    built = audit_db.run(killed)
    assert seen == [[{"segment_id": run.segment_id, "payload": expected}]]  # committed before the body ran
    assert [(event["type"], event["payload"]) for event in audit_db.events(run)] == [("tool.audited", expected)]
    assert deps.tally.drain_audits() == ()  # no result, and no second audit queued for the checkpoint
    assert len(built.census.of(Ran)) == 1

    # The stale worker.
    run = audit_db.seed_run(generation=1)
    deps = _deps(_seeded(run), "lookup")
    audit_db.execute("UPDATE runs SET generation = 2 WHERE run_id = :r", {"r": run.run_id})

    async def stale(engine: AsyncEngine) -> _Built:
        built = _build([_respond("lookup"), "done"], {"lookup": _found}, [spec], audit=_fenced_audit(engine))
        with pytest.raises(StaleGeneration):
            await asyncio.wait_for(built.agent.run("hi", deps=deps), 10)
        return built

    built = audit_db.run(stale)
    assert audit_db.events(run) == [] and deps.tally.drain_audits() == ()
    assert built.census.of(Minted) == [] and built.census.of(Ran) == []

    # The paid read whose audit unit fails.
    run = audit_db.seed_run()
    deps = _deps(_seeded(run), "paid")
    paid = _spec("paid", audit=AuditMode.BEFORE_CALL, cost=ToolCost(per_call=PER_CALL))
    recorder = BudgetEmit()

    async def failing(engine: AsyncEngine) -> _Built:
        built = _build(
            [_respond("paid"), "done"], {"paid": _found}, [paid], budget=make_budget(recorder),
            units=SqlUnitOfWorkFactory(engine), clock=lambda: NOW, audit=_fenced_audit(engine, _fails_before_commit),
        )
        with pytest.raises(RuntimeError, match="killed before the audit committed"):
            await asyncio.wait_for(built.agent.run("hi", deps=deps), 10)
        return built

    built = audit_db.run(failing)
    assert built.census.of(Minted) == [] and built.census.of(Ran) == []
    assert [event["type"] for event in audit_db.events(run)] == ["attempt.admitted", "attempt.settled"]
    assert [(r["purpose"], r["status"], r["currency"], r["bound"], r["held"], r["actual"])
            for r in audit_db.reservations(run)] == [("tool", "settled", CURRENCY, PER_CALL, 0, 0)]

    # How the writer reaches dispatch: compose builds it from its units and the run fence the host gives (with
    # the artifact store, 02.75; 02.42 wires both). Without the fence there is none, and the read is denied.
    async def composed(engine: AsyncEngine) -> tuple[KernelToolCapability, KernelToolCapability, Any, Any]:
        units = SqlUnitOfWorkFactory(engine)
        fence = make_runtime(engine, Ports()).fence
        store = FilesystemArtifactStore(tmp_path, client_id="c1", referenced=artifact_names(units, "c1"))
        ports: dict[str, Any] = dict(
            client_id="c1", deploy=load_deploy(DEV_YAML), units=units, budget=make_budget(BudgetEmit()),
            secrets=dev_secrets(), ceiling=fixed_ceiling(),
        )
        kernels = []
        for composer in (Composer(**ports, artifacts=store, fence=fence), Composer(**ports)):
            agent = (await composer.assemble(await composer.register(load_agent_spec(AGENT_YAML)))).engine
            assert isinstance(agent, Agent)
            [kernel] = [cap for cap in agent.root_capability.capabilities if isinstance(cap, KernelToolCapability)]
            kernels.append(kernel)
        return kernels[0], kernels[1], units, fence

    with tools_on_path(EXAMPLE, "tools"):
        wired, plain, units, fence = audit_db.run(composed)
    assert isinstance(wired.audit, FencedAudit) and (wired.audit.units, wired.audit.fence) == (units, fence)
    assert plain.audit is None


# --------------------------------------------------------------------------------------------
# The denial count stops the run (design §7.6 L727-729, §7.1 L560 and L574-577; spec 02 dispatch-policy §4 "Denial
# count", `outbox_events`). Runtime-level, on runtime's own harness.
# --------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def denials_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own for this module's runtime-level test, migrated to head."""
    yield from migrated_runtime_db(pg_schema)


class _CheckpointWatch(RecordingEmit):
    """The rig's emit (events' own, with a record of each draft), which looks inside each unit that emits
    `tool.denied`, just before it commits and right after the outbox's final flush of its events: the run's denial count and its
    `tool.denied` events as that unit sees them, and the count another connection sees committed (`seen`)."""

    def __init__(self) -> None:
        super().__init__()
        self.engine: Callable[[], AsyncEngine | None] = lambda: None
        self.seen: list[tuple[int, int, int]] = []
        self._watched: list[SqlUnitOfWork] = []

    def __call__(self, uow: SqlUnitOfWork, draft: EventDraft) -> None:
        super().__call__(uow, draft)  # the first emit of a unit registers the outbox's flush; this hook runs after it
        if draft.type is not EventType.TOOL_DENIED or any(each is uow for each in self._watched):
            return
        self._watched.append(uow)
        params = {"r": draft.run_id}

        async def look() -> None:
            inside = (await uow.session.execute(text("SELECT policy_denials FROM runs WHERE run_id = :r"), params))
            events = await uow.session.execute(
                text("SELECT count(*) FROM outbox_events WHERE run_id = :r AND type = 'tool.denied'"), params
            )
            engine = self.engine()
            assert engine is not None
            [outside] = await committed(engine, "SELECT policy_denials FROM runs WHERE run_id = :r", params)
            self.seen.append((inside.scalar_one(), events.scalar_one(), outside["policy_denials"]))

        # D272 (8c48f2ad): events' one private SQL flush is now the last step before COMMIT, after every ordinary
        # before_commit hook, so look right after it (an ordinary hook would see the step's events not yet inserted).
        # The outbox's queue-closure hook (registered by the first emit, so before this one) installs that flush.
        async def after_final_flush() -> None:
            flush = uow._event_flush
            assert flush is not None, "the outbox's closure hook installs the final flush"

            async def flushed_then_look() -> None:
                await flush()
                await look()

            uow._event_flush = flushed_then_look

        uow.before_commit(after_final_flush)


def _denied(run_id: str, tool_call_id: str) -> dict[str, Any]:
    """A `tool.denied` payload (contracts `ToolDenial` in JSON mode): the run, the call, the tool and the sentence
    the model read, nothing of policy's."""
    return {"run_id": run_id, "tool_call_id": tool_call_id, "tool": BLOCKED, "reason": NOT_AVAILABLE}


def _results(rig: Rig, run_id: str) -> dict[str, Any]:
    """The tool results the run stored, by call."""
    return _returns(rig.stored(run_id))


@pytest.mark.postgres
def test_third_denial_stops_run(denials_db: RuntimeDb) -> None:
    """Design §7.6 L729: after three policy denials (the default) in one run, the run stops with
    `limit_reached(denials)`. `probe.blocked` is outside the run's tools, so each call of it is denied.
    - The third denial sets the stop (`denials`): the call that reached the limit gets its denial, the call after
      it in the step the skipped-call text (02.74), and runtime ends the run `limit_reached(denials)` at the step
      boundary (02.33) with no further model request.
    - Each counted denial is a `tool.denied` event (contracts `ToolDenial`: the run, the call, the tool, the
      sentence the model read) that commits with the denial count in runtime's checkpoint (spec 02 dispatch-policy
      §4 `outbox_events`): inside each unit that emits one, the run's count is already the new one and the step's
      events are there, while another connection still sees the old count.
    - The count is seeded at claim: a resumed run that already has 2 stops at its first denial."""
    watch = _CheckpointWatch()
    rig = Rig(denials_db, [
        Turn(calls=(Call(BLOCKED, {}, id="toolu_d1"),)),
        Turn(calls=(Call(BLOCKED, {}, id="toolu_d2"),)),
        Turn(text="Trying once more.", calls=(
            Call(BLOCKED, {}, id="toolu_d3"), Call(LOOK, {"key": "a"}, id="toolu_late"),
        )),
        Turn(text="never asked"),
    ], limits=LIMITS.model_copy(update={"policy_denials": 3}), emit=watch)
    watch.engine = lambda: rig.probe.engine
    outcome = rig.execute()

    assert outcome.error is None
    run_id = outcome.lease.run_id
    run = denials_db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["policy_denials"]) == ("limit_reached", "denials", 3)
    assert len(rig.census.requests) == 3  # no request after the third denial
    assert rig.probe.looked == []  # nothing ran
    assert _results(rig, run_id) == {
        "toolu_d1": _error(NOT_AVAILABLE),
        "toolu_d2": _error(NOT_AVAILABLE),
        "toolu_d3": _error(NOT_AVAILABLE),
        "toolu_late": _skipped(LOOK, "denials"),
    }
    events = denials_db.events(run_id)
    assert [event["payload"] for event in events if event["type"] == "tool.denied"] == [
        _denied(run_id, call) for call in ("toolu_d1", "toolu_d2", "toolu_d3")
    ]
    assert watch.seen == [(1, 1, 0), (2, 2, 1), (3, 3, 2)]  # each step's checkpoint: the count and its event
    assert events[-1]["type"] == "run.limit_reached" and events[-1]["payload"]["limit_reason"] == "denials"
    result = rig.result(run_id)
    assert (result.status, result.limit_reason) == (RunStatus.LIMIT_REACHED, LimitReason.DENIALS)

    # A resumed run seeded with 2.
    rig = Rig(denials_db, [Turn(calls=(Call(BLOCKED, {}, id="toolu_once"),)), Turn(text="never asked")],
              limits=LIMITS.model_copy(update={"policy_denials": 3}))

    async def seed(lease: RunLease) -> None:
        assert rig.probe.engine is not None
        async with rig.probe.engine.begin() as conn:
            await conn.execute(text("UPDATE runs SET policy_denials = 2 WHERE run_id = :r"), {"r": lease.run_id})

    outcome = rig.execute(before_execute=seed)

    assert outcome.error is None
    run_id = outcome.lease.run_id
    run = denials_db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["policy_denials"]) == ("limit_reached", "denials", 3)
    assert len(rig.census.requests) == 1
    assert [event["payload"] for event in denials_db.events(run_id) if event["type"] == "tool.denied"] == [
        _denied(run_id, "toolu_once")
    ]


@pytest.mark.postgres
def test_run_claimed_at_denial_limit_stops_without_request(denials_db: RuntimeDb) -> None:
    """The 02.73 review's I-1: a run claimed with its denial count already at `Limits.policy_denials` (the worker
    died after the checkpoint that stored the third denial, before the run ended, and the run is claimed again)
    is stopped before it asks the model anything: the stop is set with `denials` when the deps are built, so the
    loop's checkpoint and stop check end the run `limit_reached(denials)`. No model request is sent, no call is
    made (so no new `tool.denied`) and the stored count stays 3."""
    rig = Rig(denials_db, [
        Turn(calls=(Call(BLOCKED, {}, id="toolu_never"),)), Turn(text="never asked"),
    ], limits=LIMITS.model_copy(update={"policy_denials": 3}))

    async def seed(lease: RunLease) -> None:
        assert rig.probe.engine is not None
        async with rig.probe.engine.begin() as conn:
            await conn.execute(text("UPDATE runs SET policy_denials = 3 WHERE run_id = :r"), {"r": lease.run_id})

    outcome = rig.execute(before_execute=seed)

    assert outcome.error is None
    run_id = outcome.lease.run_id
    run = denials_db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["policy_denials"]) == ("limit_reached", "denials", 3)
    assert len(rig.census.requests) == 0  # not one model request
    assert rig.probe.looked == [] and _results(rig, run_id) == {}  # no call was made, none answered
    events = denials_db.events(run_id)
    assert [event for event in events if event["type"] == "tool.denied"] == []
    assert events[-1]["type"] == "run.limit_reached" and events[-1]["payload"]["limit_reason"] == "denials"
    result = rig.result(run_id)
    assert (result.status, result.limit_reason) == (RunStatus.LIMIT_REACHED, LimitReason.DENIALS)


class _FailTheFirstDenialUnit(RecordingEmit):
    """The rig's emit (events' own, with a record of each draft), which fails the first unit that emits
    `tool.denied` with a `Conflict`, just before it commits and after the outbox flushed its events: that unit
    rolls back whole. The next unit that emits one (the run's end) commits."""

    def __init__(self) -> None:
        super().__init__()
        self.failed: list[SqlUnitOfWork] = []

    def __call__(self, uow: SqlUnitOfWork, draft: EventDraft) -> None:
        super().__call__(uow, draft)
        if draft.type is not EventType.TOOL_DENIED or self.failed:
            return
        self.failed.append(uow)

        async def fault() -> None:
            raise Conflict(ConflictKind.REQUEST_KEY_REUSED, "injected: the checkpoint unit fails after its events")

        uow.before_commit(fault)


@pytest.mark.postgres
def test_failed_checkpoint_keeps_denial_count_with_its_events(denials_db: RuntimeDb) -> None:
    """The 02.73 review's M-1: the checkpoint reads the queued denials inside its unit and clears the queue only
    after the unit committed. A checkpoint that fails (here a `Conflict` just before the commit, which rolls the
    unit back whole) leaves the queue as it was, so the run's end writes the denial count and the `tool.denied`
    events together: the run ends `failed`, and its stored `policy_denials` equals its stored `tool.denied`
    events (with the queue cleared first, the end wrote the count 1 and no event)."""
    watch = _FailTheFirstDenialUnit()
    rig = Rig(denials_db, [
        Turn(calls=(Call(BLOCKED, {}, id="toolu_d1"),)), Turn(text="never asked"),
    ], emit=watch)
    outcome = rig.execute()

    assert isinstance(outcome.error, Conflict) and len(watch.failed) == 1
    run_id = outcome.lease.run_id
    run = denials_db.run_row(run_id)
    assert (run["status"], run["policy_denials"]) == ("failed", 1)
    events = denials_db.events(run_id)
    assert [event["payload"] for event in events if event["type"] == "tool.denied"] == [_denied(run_id, "toolu_d1")]
    assert events[-1]["type"] == "run.failed" and events[-1]["payload"]["error"] == "Conflict"
    assert len(rig.census.requests) == 1  # the failed checkpoint sent nothing more
