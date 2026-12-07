"""03.02: real migration-0002 replay lookup and fail-closed dispatch preparation.

reference's scoped approval lookup precaution is exercised with real Postgres rows, including
every stored operation status. Offline SDK runs prove that lookup/preparation grants no effect.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict
from pydantic_ai import Agent
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart
from pydantic_ai.toolsets import FunctionToolset
from sqlalchemy import func, select, update

from agentogami.contracts import (
    ApprovalNever, EffectClass, Limits, OperationResolution, OperationStatus, PreparedAction,
    Principal, RunDeps, RunIdentity, RunScope, Scope, StateUnavailable, ToolContext, ToolOutcome, ToolSpec,
)
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry, replay_check, sdk_tool, tool
from agentogami.kernel.dispatch.operation_rows import insert_operation
from agentogami.kernel.dispatch.operation_lookup import ScopedOperationLookup
from agentogami.kernel.events.deltas import DeltaChannel
from agentogami.kernel.events.tool_progress import tool_progress_scope
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.census import Minted, ToolCensus
from agentogami.testing.db import PgSchema, isolated_schema, run_async
from agentogami.testing.fakes.model import ScriptedModel
from agentogami.testing.faults import PgOutage
from execution_harness import trusted_execution

pytestmark = pytest.mark.postgres
NOW = datetime(2026, 10, 13, tzinfo=timezone.utc)
DEADLINE = datetime(2030, 1, 1, tzinfo=timezone.utc)
NOT_AUTHORIZED = '{"error": "This call could not be authorized."}'


@pytest.fixture
def preparation_schema(pg_schema: PgSchema) -> Iterator[PgSchema]:
    async def go() -> None:
        engine = schema.engine()
        try:
            await upgrade(engine, contract=True)
        finally:
            await engine.dispose()

    with isolated_schema(pg_schema.url) as schema:
        run_async(go())
        yield schema


def _with_db(schema: PgSchema, body: Callable[[SqlUnitOfWorkFactory], Awaitable[Any]]) -> Any:
    async def go() -> Any:
        engine = schema.engine()
        try:
            return await body(SqlUnitOfWorkFactory(engine))
        finally:
            await engine.dispose()

    return run_async(go())


def _principal(**changes: Any) -> Principal:
    return Principal(**{"client_id": "acme", "tenant_id": "north", "subject_id": "user", "kind": "user",
                        "scopes": {"crm.write"}, **changes})


async def _seed(units: SqlUnitOfWorkFactory, status: OperationStatus, *, effect: EffectClass = EffectClass.WRITE_UNSAFE) -> Any:
    prepared = PreparedAction(
        op_id="stored-server-id", call_key=("logical-run", "call-1"), tool="crm.write", tool_version="1", effect=effect,
        args={"asset_id": "42"}, resource_key=None if effect is EffectClass.READ else "crm:asset:42",
        preconditions={"etag": "v1"}, description="Stored proposal", digest="0" * 64,
    )
    async with units(Scope(client_id="acme", tenant_id="north")) as uow:
        admitted = status not in (OperationStatus.AWAITING_APPROVAL, OperationStatus.REJECTED)
        op = await insert_operation(
            uow, prepared, status=OperationStatus.ADMITTED if status is OperationStatus.RESOLVED else status,
            idempotency_key="stored-server-id" if admitted else None, generation=7 if admitted else None,
            admitted_at=NOW if admitted else None, reason="stored reason" if status is OperationStatus.REJECTED else None,
        )
        if status is OperationStatus.RESOLVED:
            await uow.session.execute(update(tables.operations).where(tables.operations.c.op_id == op.op_id).values(
                status="resolved", resolution=OperationResolution.NOT_APPLIED.value, evidence={"verified": True},
                resolved_by="operator", resolved_at=NOW,
            ))
        return op


def test_prepare_replay_looks_up_the_exact_call_in_authenticated_tenancy(preparation_schema: PgSchema) -> None:
    async def go(units: SqlUnitOfWorkFactory) -> None:
        original = await _seed(units, OperationStatus.REJECTED)
        lookup = ScopedOperationLookup(units)
        found = await replay_check(("logical-run", "call-1"), principal=_principal(), lookup=lookup)
        assert found == original  # query the call key, not a guessed op_id
        assert await replay_check(("logical-run", "other-call"), principal=_principal(), lookup=lookup) is None
        assert await replay_check(("other-run", "call-1"), principal=_principal(), lookup=lookup) is None
        for changes in ({"tenant_id": "south"}, {"client_id": "other-client"}):
            principal = Principal.model_validate({**_principal().model_dump(), **changes})
            assert await replay_check(("logical-run", "call-1"), principal=principal, lookup=lookup) is None

    _with_db(preparation_schema, go)


def test_prepare_replay_database_failure_is_never_an_absent_operation(preparation_schema: PgSchema) -> None:
    with PgOutage(preparation_schema.url) as proxy:
        proxy.cut()
        failed_schema = replace(preparation_schema, url=proxy.url)

        async def go(units: SqlUnitOfWorkFactory) -> None:
            with pytest.raises(StateUnavailable):
                await replay_check(("logical-run", "call-1"), principal=_principal(), lookup=ScopedOperationLookup(units))

        _with_db(failed_schema, go)


class Inputs(BaseModel):
    model_config = ConfigDict(extra="allow")
    asset_id: str


class _Stop:
    def is_set(self) -> bool:
        return False

    def reason(self) -> None:
        return None

    def set(self, reason: str) -> None:
        raise AssertionError(reason)


def _deps() -> RunDeps:
    identity = RunIdentity(principal=_principal(), acting_as=None, session_id="session", run_id="logical-run",
                           segment_id="segment", root_run_id="logical-run", parent_run_id=None,
                           policy_revision=1, generation=7)
    return RunDeps(identity=identity, scope=RunScope(allowed_tools={"crm.write"}, depth=0, deadline=DEADLINE,
                   limits=Limits(model_requests=10, tool_calls=10, active_time_s=60.0, policy_denials=3, spend=0)),
                   stop=_Stop())


def _spec(**changes: Any) -> ToolSpec:
    return ToolSpec(**{
        "name": "crm.write", "version": "1", "input_model": Inputs, "effect": EffectClass.WRITE_UNSAFE,
        "scopes": {"crm.write"}, "approval": ApprovalNever(),
        "resolve_resource": lambda args, ctx: f"crm:asset:{args.asset_id}", **changes,
    })


async def _dispatch(units: SqlUnitOfWorkFactory | None, spec: ToolSpec, *, client_deps: Any = None,
                    args: dict[str, Any] | None = None, effects: list[Any] | None = None,
                    with_lookup: bool = True, execution=None) -> tuple[Any, ToolCensus, list[Any], RunDeps]:
    seen: list[Any] = [] if effects is None else effects

    @tool(spec)
    async def connector(action: Any, context: ToolContext) -> ToolOutcome:
        seen.append((action, context))
        return ToolOutcome.success(model_result="effect executed", receipt=None)

    census, registry = ToolCensus(), ToolRegistry()
    kernel = KernelToolCapability(registry, units=units, client_deps=client_deps, observer=census,
                                  replay_lookup=ScopedOperationLookup(units) if units is not None and with_lookup else None,
                                  execution=execution)
    made = sdk_tool(connector, client_deps=client_deps)
    registry.register(spec, made.function)
    fake = ScriptedModel([ModelResponse(parts=[ToolCallPart("crm.write", args or {"asset_id": "42"},
                                                         tool_call_id="call-1")]), "done"])
    agent = Agent(fake, toolsets=[kernel.guard(FunctionToolset([made]))], capabilities=[kernel], end_strategy="early")
    deps = _deps()
    result = await agent.run("hi", deps=deps)
    return result, census, seen, deps


def _returns(result: Any) -> list[Any]:
    return [part.content for message in result.all_messages() if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, ToolReturnPart)]


@pytest.mark.parametrize("status", list(OperationStatus))
def test_prepare_existing_operation_never_reaches_a_connector(preparation_schema: PgSchema, status: OperationStatus) -> None:
    callbacks: list[str] = []

    async def go(units: SqlUnitOfWorkFactory) -> None:
        await _seed(units, status)
        spec = _spec(resolve_resource=lambda args, ctx: callbacks.append("resource") or "crm:asset:42")
        channel = DeltaChannel()
        owner = (7, "segment")
        channel.begin("logical-run", owner)
        async with channel.subscribe("logical-run") as feed, tool_progress_scope(channel, "logical-run", owner):
            result, census, seen, deps = await _dispatch(units, spec,
                                                       args={"asset_id": "42", "client_id": "evil", "tenant_id": "evil"})
            channel.end("logical-run", owner=owner)
            assert [item async for item in feed] == []  # 02.24: a replay never announces a body
        assert _returns(result) == [NOT_AUTHORIZED]
        assert seen == [] and census.of(Minted) == [] and callbacks == []
        assert deps.tally.denials == 0 and deps.tally.drain_audits() == ()

    _with_db(preparation_schema, go)


@pytest.mark.parametrize("effect", [EffectClass.WRITE_UNSAFE, EffectClass.WRITE_IDEMPOTENT,
                                    EffectClass.WRITE_RECONCILABLE, EffectClass.EXECUTE])
def test_prepare_new_write_uses_client_context_and_writes_no_durable_rows(preparation_schema: PgSchema,
                                                                       effect: EffectClass) -> None:
    deps = object()
    callbacks: list[str] = []

    def resource(args: Inputs, context: ToolContext) -> str:
        assert context.deps is deps and not isinstance(context.deps, RunDeps)
        assert isinstance(args, Inputs) and args.asset_id == "42"
        assert not hasattr(context, "identity") and not hasattr(context, "run_id")
        callbacks.append("resource")
        return "crm:asset:42"

    def preconditions(args: Inputs, context: ToolContext) -> dict[str, Any]:
        assert context.deps is deps
        callbacks.append("preconditions")
        return {"etag": "v1"}

    def describe(args: Inputs) -> str:
        callbacks.append("describe")
        return "Change asset 42"

    execution = trusted_execution("crm.write") if effect is EffectClass.EXECUTE else None
    if execution is not None:
        assert execution.permits("crm.write")

    async def go(units: SqlUnitOfWorkFactory) -> None:
        result, census, seen, _ = await _dispatch(
            units, _spec(effect=effect, resolve_resource=resource, resolve_preconditions=preconditions, describe=describe),
            client_deps=deps, args={"asset_id": "42", "client_id": "evil", "tenant_id": "evil", "op_id": "evil"},
            execution=execution,
        )
        assert callbacks == ["resource", "preconditions", "describe"]
        assert seen == [] and census.of(Minted) == [] and len(_returns(result)) == 1
        if execution is not None:
            assert execution.backend.calls == []
        async with units(Scope(client_id="acme", tenant_id="north")) as uow:
            for table in (tables.operations, tables.approvals):
                assert (await uow.session.execute(select(func.count()).select_from(table))).scalar_one() == 0

    _with_db(preparation_schema, go)


def test_prepare_store_failure_at_the_dispatch_seam_runs_no_callbacks_or_body(preparation_schema: PgSchema) -> None:
    effects: list[Any] = []
    callbacks: list[Any] = []
    spec = _spec(resolve_resource=lambda args, ctx: callbacks.append(args) or "crm")
    with PgOutage(preparation_schema.url) as proxy:
        proxy.cut()

        async def go(units: SqlUnitOfWorkFactory) -> None:
            with pytest.raises(StateUnavailable):
                await _dispatch(units, spec, effects=effects)

        _with_db(replace(preparation_schema, url=proxy.url), go)
    assert effects == [] and callbacks == []


def test_prepare_invalid_sdk_arguments_do_not_even_attempt_replay_lookup(preparation_schema: PgSchema) -> None:
    callbacks: list[Any] = []
    with PgOutage(preparation_schema.url) as proxy:
        proxy.cut()

        async def go(units: SqlUnitOfWorkFactory) -> None:
            result, census, seen, deps = await _dispatch(
                units, _spec(resolve_resource=lambda args, ctx: callbacks.append(args) or "crm"), args={"asset_id": 42},
            )
            assert seen == [] and census.of(Minted) == [] and callbacks == []
            assert any(isinstance(part, RetryPromptPart) for message in result.all_messages()
                       if isinstance(message, ModelRequest) for part in message.parts)
            assert deps.tally.denials == 0

        _with_db(replace(preparation_schema, url=proxy.url), go)
        assert proxy.connections == 0


@pytest.mark.parametrize("failure,expected_callbacks", [
    ("missing_resource", []),
    *((case, ["resource"]) for case in ("blank_resource", "null_resource", "number_resource", "nul_resource",
                                       "surrogate_resource", "resource_error")),
    *((case, ["resource", "preconditions"]) for case in
      ("preconditions_error", "preconditions_list", "preconditions_object", "preconditions_nan", "preconditions_bad_key")),
    *((case, ["resource", "preconditions", "describe"]) for case in
      ("describe_error", "describe_number", "describe_surrogate")),
])
def test_prepare_callback_failures_close_dispatch_before_any_effect(
    preparation_schema: PgSchema, failure: str, expected_callbacks: list[str], caplog: pytest.LogCaptureFixture,
) -> None:
    callbacks: list[str] = []

    def resource(args: Inputs, ctx: ToolContext) -> Any:
        callbacks.append("resource")
        if failure == "resource_error":
            raise RuntimeError("secret-callback-content")
        return {"blank_resource": " \t", "null_resource": None, "number_resource": 42,
                "nul_resource": "crm\x00asset", "surrogate_resource": "crm\ud800"}.get(failure, "crm:asset:42")

    def preconditions(args: Inputs, ctx: ToolContext) -> Any:
        callbacks.append("preconditions")
        if failure == "preconditions_error":
            raise RuntimeError("secret-callback-content")
        return {"preconditions_list": [], "preconditions_object": {"v": object()},
                "preconditions_nan": {"v": float("nan")}, "preconditions_bad_key": {42: "v"}}.get(failure, {"etag": "v1"})

    def describe(args: Inputs) -> Any:
        callbacks.append("describe")
        if failure == "describe_error":
            raise RuntimeError("secret-callback-content")
        return {"describe_number": 42, "describe_surrogate": "review\ud800"}.get(failure, "Change asset 42")

    async def go(units: SqlUnitOfWorkFactory) -> None:
        result, census, seen, deps = await _dispatch(units, _spec(
            resolve_resource=None if failure == "missing_resource" else resource,
            resolve_preconditions=preconditions, describe=describe,
        ))
        assert _returns(result) == [NOT_AUTHORIZED]
        assert seen == [] and census.of(Minted) == [] and callbacks == expected_callbacks
        assert deps.tally.denials == 0 and deps.tally.drain_audits() == ()

    _with_db(preparation_schema, go)
    assert "secret-callback-content" not in caplog.text


@pytest.mark.parametrize("effect", [EffectClass.WRITE_UNSAFE, EffectClass.WRITE_IDEMPOTENT,
                                    EffectClass.WRITE_RECONCILABLE, EffectClass.EXECUTE])
def test_prepare_write_without_lookup_units_never_calls_client_code(effect: EffectClass) -> None:
    callbacks: list[Any] = []
    spec = _spec(effect=effect, resolve_resource=lambda args, ctx: callbacks.append(args) or "crm")
    result, census, seen, _ = run_async(_dispatch(None, spec))
    assert seen == [] and census.of(Minted) == [] and callbacks == []
    assert len(_returns(result)) == 1


@pytest.mark.parametrize("effect", [EffectClass.WRITE_UNSAFE, EffectClass.WRITE_IDEMPOTENT,
                                    EffectClass.WRITE_RECONCILABLE, EffectClass.EXECUTE])
def test_prepare_write_without_lookup_port_never_calls_client_code(preparation_schema: PgSchema,
                                                                   effect: EffectClass) -> None:
    callbacks: list[Any] = []
    spec = _spec(effect=effect, resolve_resource=lambda args, ctx: callbacks.append(args) or "crm")

    async def go(units: SqlUnitOfWorkFactory) -> None:
        result, census, seen, _ = await _dispatch(units, spec, with_lookup=False)
        assert seen == [] and census.of(Minted) == [] and callbacks == []
        assert len(_returns(result)) == 1

    _with_db(preparation_schema, go)


def test_prepare_existing_approved_read_never_reexecutes_its_body(preparation_schema: PgSchema) -> None:
    async def go(units: SqlUnitOfWorkFactory) -> None:
        await _seed(units, OperationStatus.SUCCEEDED, effect=EffectClass.READ)
        result, census, seen, _ = await _dispatch(units, _spec(effect=EffectClass.READ))
        assert _returns(result) == [NOT_AUTHORIZED] and seen == [] and census.of(Minted) == []

    _with_db(preparation_schema, go)


def test_prepare_free_read_with_units_keeps_the_existing_read_path(preparation_schema: PgSchema) -> None:
    def unused(*args: Any) -> Any:
        raise AssertionError("READ never resolves write-only fields")

    async def go(units: SqlUnitOfWorkFactory) -> None:
        result, census, seen, _ = await _dispatch(units, _spec(effect=EffectClass.READ, resolve_resource=unused,
                                                            resolve_preconditions=unused, describe=unused))
        assert _returns(result) == ["effect executed"] and len(seen) == len(census.of(Minted)) == 1

    _with_db(preparation_schema, go)
