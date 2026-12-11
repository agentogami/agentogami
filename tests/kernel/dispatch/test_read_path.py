"""T02.71: the free READ path in dispatch (work item 02.71; spec 02 dispatch-policy §5 row 02.71, §6
T02.71, §10; design §7.3 steps 1–8, READ column; §7.5; §7.6 L727–732).

- `test_args_canonical_and_immutable`: the prepared action's args are canonical and read-only, its
  digest is sha256 over `DIGEST_INPUTS` as canonical JSON, its `op_id` comes from the call key, and a
  value JSON has no form for is refused.
- `test_invalid_args_counted_retry`: args the tool's schema refuses (the SDK) or its `input_model`
  refuses (dispatch) go back to the model as the SDK's retry and count against the tool's retries;
  nothing runs and no token is minted.
- `test_free_read_audit_queued`: an allowed READ runs once with an `AuthorizedAction` whose
  `prepared.args` are the canonical args, and one `ReadAudit` waits in the run's tally.
- `test_validated_args_reach_the_tool_as_declared`, `test_the_tool_gets_the_args_that_were_digested`:
  the tool is handed the args the SDK validated, as Python objects (a datetime stays a datetime, a
  tuple a tuple), and they are the args whose JSON form `prepared.args` holds and whose digest the
  token is bound to.
- `test_the_authorized_action_ends_with_the_call`: `authorized_action()` is set only while the call
  runs, checked in the call's own task.
- Each Deny, the stage-2 restrictions (an `unknown` tool, a write), a policy error, the `op_id` on a
  resume, the token's digest, the presented result, the replay stub and a run with no `RunDeps`.
- A failed read (02.72, I4; design §7.3 step 6, READ column: "a timeout is simply a failed read"): a read
  whose body raises answers with `{"error": "<Type>: <message>"}`, sanitized and redacted, and the run
  goes on; the SDK's control flow and the kernel's own errors still go on as they were raised.

Offline: 00.6's scripted model. Async code runs with `asyncio.run(...)`.
"""

from __future__ import annotations

import ast
import asyncio
import datetime as dt
import decimal
import enum
import hashlib
import json
import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, Field, StringConstraints, ValidationError, create_model
from pydantic_ai import (
    Agent,
    AgentRunResult,
    ApprovalRequired,
    CallDeferred,
    DeferredToolRequests,
    ModelRetry,
    RunContext,
    Tool,
    UnexpectedModelBehavior,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import SkipToolExecution
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart
from pydantic_ai.toolsets import FunctionToolset

import agentogami.kernel.dispatch as dispatch
import agentogami.kernel.dispatch.capability as capability
from agentogami.contracts import (
    DIGEST_INPUTS,
    ApprovalNever,
    ApprovalWhen,
    AuthorityWidening,
    AuthorizedAction,
    Cancelled,
    EffectClass,
    GovernanceBypass,
    GuardViolation,
    KernelStop,
    LimitReached,
    Limits,
    OutcomeKind,
    Principal,
    ReadAudit,
    RunDeps,
    RunIdentity,
    RunScope,
    RunTally,
    StaleGeneration,
    StateUnavailable,
    ToolDenial,
    ToolOutcome,
    ToolSpec,
)
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry, authorized_action, prepare
from agentogami.kernel.dispatch.prepare import action_digest
from agentogami.kernel.policy import APPROVAL_NOT_ADMITTED
from agentogami.testing.census import Denied, Minted, Ran, ToolCensus
from agentogami.testing.fakes.model import ScriptedModel
from execution_harness import trusted_execution

DEADLINE = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
NOT_AVAILABLE = '{"error": "This tool is not available in this run."}'
NOT_ALLOWED = '{"error": "This account is not allowed to use this tool. Ask the account owner or the operator for access if it is needed."}'
NOT_AUTHORIZED = '{"error": "This call could not be authorized."}'
NOT_ADMITTED = json.dumps({"error": APPROVAL_NOT_ADMITTED.reason})
CANNOT_RUN = '{"error": "This tool cannot run in this assistant."}'

# --------------------------------------------------------------------------------------------
# The run's deps, as runtime builds them (design §7.1 L557–558), and a READ tool.
# --------------------------------------------------------------------------------------------


class _Stop:
    """A `StopSignal` that nothing sets here (02.74 sets it)."""

    def __init__(self) -> None:
        self._reason: str | None = None

    def is_set(self) -> bool:
        return self._reason is not None

    def reason(self) -> str | None:
        return self._reason

    def set(self, reason: str) -> None:
        self._reason = reason


def _identity(run_id: str = "run-1", segment_id: str = "segment-1", subject_id: str = "user-1") -> RunIdentity:
    principal = Principal(client_id="acme", tenant_id="acme", subject_id=subject_id, kind="user", scopes={"crm.read"})
    return RunIdentity(
        principal=principal, acting_as=None, session_id="session-1", run_id=run_id, segment_id=segment_id,
        root_run_id=run_id, parent_run_id=None, policy_revision=1, generation=7,
    )


def _deps(*tools: str, identity: RunIdentity | None = None) -> RunDeps:
    limits = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=0)
    scope = RunScope(allowed_tools=set(tools), limits=limits, depth=0, deadline=DEADLINE)
    return RunDeps(identity=identity or _identity(), scope=scope, stop=_Stop())


class _Query(BaseModel):
    q: str


class _Page(BaseModel):
    size: int


class _Color(enum.Enum):
    RED = "red"


def _spec(name: str = "lookup", **changes: Any) -> ToolSpec:
    fields: dict[str, Any] = dict(
        name=name, version="1", input_model=_Query, effect=EffectClass.READ, scopes=["crm.read"], approval=ApprovalNever()
    )
    return ToolSpec(**{**fields, **changes})


@dataclass
class Read:
    """An agent built as compose will build it: the kernel capability first, its guard on the toolset."""

    census: ToolCensus
    kernel: KernelToolCapability
    fake: ScriptedModel
    agent: Agent[Any, Any]
    seen: list[tuple[AuthorizedAction | None, dict[str, Any], int]] = field(default_factory=list)
    """What each run of a tool body saw: the authorized action, its args and `ctx.retry`."""

    def run(self, deps: RunDeps | None) -> AgentRunResult[Any]:
        return asyncio.run(asyncio.wait_for(self.agent.run("hi", deps=deps), timeout=10))


Body = Callable[[str], Any]


def _read(
    script: Sequence[Any],
    *specs: ToolSpec,
    body: Body | None = None,
    inner: Sequence[AbstractCapability[Any]] = (),
    max_retries: int = 1,
    function: Callable[..., Any] | None = None,
    output_type: Any = str,
    execution=None,
) -> Read:
    """One tool per spec, `lookup(q: str)` by default, each reporting its run to the census. With
    `function`, each tool is that function instead: it reports what it saw itself."""
    census = ToolCensus()
    registry = ToolRegistry()
    kernel = KernelToolCapability(registry, observer=census, execution=execution)
    read = Read(census, kernel, ScriptedModel(list(script)), agent=None)  # type: ignore[arg-type]

    def tool(name: str) -> Tool[Any]:
        if function is not None:
            return Tool(function, name=name, max_retries=max_retries)

        async def run(ctx: RunContext[Any], q: str) -> Any:
            census.ran(name, ctx)
            read.seen.append((authorized_action(), {"q": q}, ctx.retry))
            return body(q) if body is not None else f"{name} found {q}"

        return Tool(run, name=name, max_retries=max_retries)

    tools = [tool(spec.name) for spec in specs or (_spec(),)]
    for spec, made in zip(specs or (_spec(),), tools):
        registry.register(spec, made.function)
    read.agent = Agent(
        read.fake, toolsets=[kernel.guard(FunctionToolset(tools))], capabilities=[kernel, *inner], end_strategy="early",
        output_type=output_type,
    )
    return read


def _call(name: str = "lookup", args: dict[str, Any] | None = None, call_id: str = "call-1") -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(name, {"q": "x"} if args is None else args, tool_call_id=call_id)])


def _returns(messages: Sequence[ModelMessage]) -> list[ToolReturnPart]:
    return [part for m in messages if isinstance(m, ModelRequest) for part in m.parts if isinstance(part, ToolReturnPart)]


def _retries(messages: Sequence[ModelMessage]) -> list[RetryPromptPart]:
    return [part for m in messages if isinstance(m, ModelRequest) for part in m.parts if isinstance(part, RetryPromptPart)]


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


# --------------------------------------------------------------------------------------------
# T02.71.
# --------------------------------------------------------------------------------------------


def test_args_canonical_and_immutable() -> None:
    """Design §7.3 step 2, §5 L425–434: canonical args, immutable from here; the digest over
    `DIGEST_INPUTS` as canonical JSON (spec 02 §5 row 02.71); `op_id` from the call key."""
    identity, spec = _identity(), _spec()
    args = {"q": "zürich", "page": {"size": 10, "of": [2.5, None, True]}}
    one = prepare(identity, spec, tool_call_id="call-1", args=args)
    reordered = prepare(identity, spec, tool_call_id="call-1", args={"page": {"of": [2.5, None, True], "size": 10}, "q": "zürich"})
    assert (one.digest, one.op_id) == (reordered.digest, reordered.op_id)
    assert one.call_key == ("run-1", "call-1") and one.resource_key is None and dict(one.preconditions) == {}
    assert (one.tool, one.tool_version, one.effect) == ("lookup", "1", EffectClass.READ)
    # The digest: sha256 over the seven inputs, in canonical JSON (non-ASCII kept, no NaN).
    inputs = dict(zip(DIGEST_INPUTS, (
        "acme", identity.principal.model_dump(mode="json"), "lookup", "1", args, None, {},
    )))
    assert one.digest == hashlib.sha256(_canonical(inputs).encode("utf-8")).hexdigest()
    # One op_id per call key: another call with the same args has the digest, not the op_id.
    other = prepare(identity, spec, tool_call_id="call-2", args=args)
    assert other.digest == one.digest and other.op_id != one.op_id
    # Each other input changes the digest.
    assert prepare(identity, _spec(version="2"), tool_call_id="call-1", args=args).digest != one.digest
    assert prepare(identity, spec, tool_call_id="call-1", args={**args, "q": "zurich"}).digest != one.digest
    assert prepare(_identity(subject_id="user-2"), spec, tool_call_id="call-1", args=args).digest != one.digest
    # Read-only all the way down.
    with pytest.raises(TypeError):
        one.args["q"] = "other"  # type: ignore[index]
    with pytest.raises(TypeError):
        one.args["page"]["size"] = 11  # type: ignore[index]
    with pytest.raises(AttributeError):
        one.args["page"]["of"].append(3)  # type: ignore[attr-defined]
    with pytest.raises(ValidationError):
        one.args = {}  # type: ignore[misc]
    assert dict(one.args) == dict(reordered.args)
    # The validated args are read in JSON mode (I2): a datetime, a tuple and a nested model become
    # their JSON values, and the digest is the one of those values, so prepare and the guard's
    # re-check (`ledger.TokenBinding.check`, which hands `action_digest` the validated args) agree.
    validated = {"when": dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc), "ids": (1, 2), "page": _Page(size=3)}
    as_json = {"when": "2026-01-02T03:04:05Z", "ids": [1, 2], "page": {"size": 3}}
    # These SDK types need their own declared schema; _Query discards all three kwargs.
    typed_spec = _spec(input_model=create_model("TypedReadInputs", when=(dt.datetime, ...),
                                              ids=(tuple[int, ...], ...), page=(_Page, ...)))
    converted = prepare(identity, typed_spec, tool_call_id="call-1", args=validated)
    assert converted.model_dump(mode="json")["args"] == as_json
    assert converted.digest == prepare(identity, typed_spec, tool_call_id="call-1", args=as_json).digest
    assert converted.digest == action_digest(
        identity.principal, tool="lookup", version="1", args=validated, resource=None, preconditions={}
    )
    # A value JSON has no form for is still refused, never given a fallback text: an unknown type
    # (alone, in a list, in a set), NaN and infinity, by `prepare` and by the digest the guard asks
    # for; and a lone surrogate, by the prepared action.
    for bad in ({"x": object()}, {"x": [object()]}, {"x": {1, object()}}, {"n": float("nan")}, {"n": float("inf")}):
        with pytest.raises((TypeError, ValueError)):
            prepare(identity, spec, tool_call_id="call-1", args=bad)
        with pytest.raises((TypeError, ValueError)):
            action_digest(identity.principal, tool="lookup", version="1", args=bad, resource=None, preconditions={})
    with pytest.raises((TypeError, ValueError)):
        prepare(identity, spec, tool_call_id="call-1", args={"q": "\ud800"})


class _Strict(BaseModel):
    q: str = Field(min_length=2)


def test_invalid_args_counted_retry() -> None:
    """§7.6 L732: invalid args use the SDK's counted retries. The SDK validates against the tool's
    own schema before any hook (`tool_manager.py:validate_tool_call`); dispatch validates against
    `ToolSpec.input_model`, which may be stricter, and raises `ModelRetry`, which the SDK counts
    (`tool_manager.py:_run_execute_hooks`, L341–350). Neither runs the body or mints a token."""
    script = [
        _call(args={"q": 5}, call_id="call-1"),  # the tool's schema refuses it: no hook sees it
        _call(args={"q": "x"}, call_id="call-2"),  # `input_model` refuses it: dispatch's retry
        _call(args={"q": "xy"}, call_id="call-3"),
        "done",
    ]
    read = _read(script, _spec(input_model=_Strict), max_retries=2)
    result = read.run(_deps("lookup"))
    assert result.output == "done"
    first, second = _retries(result.all_messages())
    assert (first.tool_call_id, second.tool_call_id) == ("call-1", "call-2")
    assert "at least 2 characters" in second.model_response()
    # Both counted: the call that ran saw two retries spent.
    assert [(action.prepared.call_key, q, retry) for action, q, retry in read.seen if action] == [
        (("run-1", "call-3"), {"q": "xy"}, 2)
    ]
    assert [(m.tool_call_id, m.tool_name) for m in read.census.of(Minted)] == [("call-3", "lookup")]
    assert read.census.of(Denied) == []
    # Spent: one retry left over, and the next invalid call ends the run.
    read = _read([_call(args={"q": "x"}, call_id="call-1"), _call(args={"q": "y"}, call_id="call-2")],
                 _spec(input_model=_Strict), max_retries=1)
    with pytest.raises(UnexpectedModelBehavior, match="exceeded max retries count of 1"):
        read.run(_deps("lookup"))
    assert read.seen == [] and read.census.of(Minted) == []


# The read path's modules. `artifacts.py` is left out: it is 02.12's store adapter, and imports
# `sqlalchemy` and `agentogami.kernel.state` on purpose.
READ_PATH_MODULES = ("capability", "prepare", "ledger", "guard", "registry", "observer")


def test_free_read_audit_queued() -> None:
    """§7.3 READ column: an allowed free read executes with its `AuthorizedAction` and the token,
    its result is presented as is, and its audit is queued in the run's tally for the checkpoint
    (§7.1 L560, 02.32), not committed: dispatch has no database step for it."""
    deps = _deps("lookup")
    read = _read([_call(args={"q": "x"}), "done"])
    result = read.run(deps)
    [(action, args, _retry)] = read.seen
    assert action is not None and args == {"q": "x"}
    prepared = action.prepared
    assert dict(prepared.args) == {"q": "x"} and prepared.call_key == ("run-1", "call-1")
    assert (action.approval_id, action.reservation_id) == (None, None)
    assert (action.idempotency_key, action.generation) == (prepared.op_id, 7)
    assert [part.content for part in _returns(result.all_messages())] == ["lookup found x"]
    # Exactly one audit, then the queue is empty.
    assert deps.tally.drain_audits() == (
        ReadAudit(run_id="run-1", tool_call_id="call-1", tool="lookup", digest=prepared.digest,
                  outcome=OutcomeKind.SUCCESS, artifact_ref=None),
    )
    assert deps.tally.drain_audits() == () and deps.tally.denials == 0
    assert [run.tool_name for run in read.census.of(Ran)] == ["lookup"]
    assert read.census.check(result.all_messages()) == []
    # Nothing is committed: the read path imports no store.
    package = Path(dispatch.__file__).parent
    for module in (package / f"{name}.py" for name in READ_PATH_MODULES):
        imported = {
            name
            for node in ast.walk(ast.parse(module.read_text(encoding="utf-8")))
            for name in (
                [alias.name for alias in node.names] if isinstance(node, ast.Import)
                else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            )
        }
        assert not {n for n in imported if n.startswith(("agentogami.kernel.state", "sqlalchemy", "psycopg"))}, module


# --------------------------------------------------------------------------------------------
# Execute: the tool is handed the args the SDK validated, bound to the digest (I2, M1).
# --------------------------------------------------------------------------------------------

_UUID = uuid.UUID("12345678-1234-5678-1234-567812345678")
UTC = dt.timezone.utc

# annotation, what the model sends, what the tool must receive, the JSON form `prepared.args` holds
_DECLARED = [
    pytest.param(dt.datetime, "2026-01-02T03:04:05Z", dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
                 "2026-01-02T03:04:05Z", id="datetime"),
    pytest.param(dt.date, "2026-01-02", dt.date(2026, 1, 2), "2026-01-02", id="date"),
    pytest.param(tuple[int, ...], [1, 2], (1, 2), [1, 2], id="tuple"),
    pytest.param(_Page, {"size": 10}, _Page(size=10), {"size": 10}, id="nested-model"),
    pytest.param(list[_Page], [{"size": 1}, {"size": 2}], [_Page(size=1), _Page(size=2)],
                 [{"size": 1}, {"size": 2}], id="models-in-a-list"),
    pytest.param(uuid.UUID, str(_UUID), _UUID, str(_UUID), id="uuid"),
    pytest.param(decimal.Decimal, "1.50", decimal.Decimal("1.50"), "1.50", id="decimal"),
    pytest.param(_Color, "red", _Color.RED, "red", id="enum"),
    pytest.param(set[int], [3, 1], {1, 3}, [1, 3], id="set"),
]


def _taking(annotation: Any, received: list[tuple[Any, AuthorizedAction | None]]) -> Callable[..., Any]:
    """A READ tool function with one parameter, `value`, declared as `annotation`."""

    async def run(ctx: RunContext[Any], value: Any) -> str:
        received.append((value, authorized_action()))
        return "ok"

    # The test module's annotations are strings; this one is the type itself.
    run.__annotations__ = {"ctx": RunContext[Any], "value": annotation, "return": str}
    return run


class _Value(BaseModel):
    value: Any


@pytest.mark.parametrize(("annotation", "sent", "expected", "as_json"), _DECLARED)
def test_validated_args_reach_the_tool_as_declared(annotation: Any, sent: Any, expected: Any, as_json: Any) -> None:
    """I2: the SDK hands over args already validated as Python objects. A READ tool with a datetime,
    a tuple or a nested-model parameter runs, and gets that type, not the JSON text of it: the
    canonical args (`prepared.args`) are their JSON form, and the token's digest is the one of the
    validated args, so the guard lets exactly these through."""
    deps = _deps("lookup")
    received: list[tuple[Any, AuthorizedAction | None]] = []
    # Match the SDK signature instead of erasing its runtime types through value: Any.
    declared = create_model("DeclaredReadInputs", value=(annotation, ...))
    read = _read([_call(args={"value": sent}), "done"], _spec(input_model=declared),
                 function=_taking(annotation, received))
    result = read.run(deps)
    assert [part.content for part in _returns(result.all_messages())] == ["ok"]
    [(value, action)] = received
    assert type(value) is type(expected) and value == expected
    assert action is not None
    prepared = action.prepared
    assert prepared.model_dump(mode="json")["args"] == {"value": as_json}
    # Bound to the validated args the tool received: whatever runs is what was prepared.
    assert prepared.digest == action_digest(
        _identity().principal, tool="lookup", version="1", args={"value": value}, resource=None, preconditions={}
    )
    assert [m.digest for m in read.census.of(Minted)] == [prepared.digest]
    [audit] = deps.tally.drain_audits()
    assert audit.outcome is OutcomeKind.SUCCESS and deps.tally.denials == 0
    assert read.census.check(result.all_messages()) == []


_Normal = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True)]


class _NormalQuery(BaseModel):
    q: _Normal


def test_the_tool_gets_the_args_that_were_digested() -> None:
    """M1 (fault F10b): the args the tool receives are the ones whose JSON form is `prepared.args` and
    whose digest is `prepared.digest`. The input normalizes (strips, lowercases), so the raw args the
    model sent differ from the validated ones: handing the tool the raw args would be a call the
    token was not minted for, and the guard refuses it."""
    raw = {"q": "  ZÜRICH "}
    received: list[tuple[Any, AuthorizedAction | None]] = []

    async def run(ctx: RunContext[Any], q: _Normal) -> str:
        received.append(({"q": q}, authorized_action()))
        return "ok"

    deps = _deps("lookup")
    read = _read([_call(args=raw), "done"], _spec(input_model=_NormalQuery), function=run)
    result = read.run(deps)
    assert [part.content for part in _returns(result.all_messages())] == ["ok"]
    [(args, action)] = received
    assert action is not None and args == {"q": "zürich"} and args != raw
    prepared = action.prepared
    assert prepared.model_dump(mode="json")["args"] == args
    principal = _identity().principal
    assert prepared.digest == action_digest(principal, tool="lookup", version="1", args=args, resource=None, preconditions={})
    assert prepared.digest != action_digest(principal, tool="lookup", version="1", args=raw, resource=None, preconditions={})
    assert [m.digest for m in read.census.of(Minted)] == [prepared.digest]


@dataclass
class _WatchAuthorized(AbstractCapability[Any]):
    """Inside the kernel capability: what `authorized_action()` is inside the call, and after it, in
    the call's own task (the SDK runs each tool call as a task with a copy of the context)."""

    seen: list[tuple[str, AuthorizedAction | None]] = field(default_factory=list)

    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        self.seen.append(("inside", authorized_action()))
        return await handler(args)

    async def after_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, result: Any) -> Any:
        self.seen.append(("after", authorized_action()))
        return result

    async def on_tool_execute_error(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, error: Exception) -> Any:
        self.seen.append(("error", authorized_action()))
        raise error


def _raising(error: BaseException) -> Body:
    """A tool body that raises `error`."""

    def body(q: str) -> str:
        raise error

    return body


def test_the_authorized_action_ends_with_the_call() -> None:
    """M2 (fault F13): `authorized_action()` is set while the call runs and reset when it ends,
    whether the read returned or raised. Checked from the call's own task, in a hook after the kernel
    capability's `wrap_tool_execute`: a check after `asyncio.run` sees a fresh context, which a
    leaked value never reaches."""
    watch = _WatchAuthorized()
    read = _read([_call(), "done"], inner=[watch])
    read.run(_deps("lookup"))
    [(action, _args, _retry)] = read.seen
    assert action is not None
    assert [name for name, _seen in watch.seen] == ["inside", "after"]
    assert watch.seen[0][1] is action and watch.seen[1][1] is None

    # A body that raises is a failed read now (I4): the call returns, and the action is reset.
    watch = _WatchAuthorized()
    read = _read([_call(), "done"], body=_raising(RuntimeError("destination down")), inner=[watch])
    read.run(_deps("lookup"))
    assert [name for name, _seen in watch.seen] == ["inside", "after"]
    assert watch.seen[0][1] is not None and watch.seen[1][1] is None

    # An error that goes on (a kernel refusal) leaves through the error hook, and the action is reset.
    watch = _WatchAuthorized()
    read = _read([_call(), "done"], body=_raising(GuardViolation("refused")), inner=[watch])
    with pytest.raises(GuardViolation, match="refused"):
        read.run(_deps("lookup"))
    assert [name for name, _seen in watch.seen] == ["inside", "error"]
    assert watch.seen[0][1] is not None and watch.seen[1][1] is None


# --------------------------------------------------------------------------------------------
# Evaluate: a Deny is the call's result, with no internals, and counts; stage 2's restrictions don't.
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("deps_tools", "spec", "reason"),
    [
        pytest.param(("other",), _spec(), NOT_AVAILABLE, id="out-of-scope"),
        pytest.param(("lookup",), _spec(scopes=["crm.write"]), NOT_ALLOWED, id="missing-scope"),
    ],
)
def test_a_policy_denial_is_the_result_and_counts(deps_tools: tuple[str, ...], spec: ToolSpec, reason: str) -> None:
    deps = _deps(*deps_tools)
    read = _read([_call(), "done"], spec)
    result = read.run(deps)
    assert read.seen == [] and read.census.of(Ran) == [] and read.census.of(Minted) == []
    [returned] = _returns(result.all_messages())
    assert returned.content == reason
    assert "crm.write" not in reason and "other" not in reason
    assert deps.tally.denials == 1 and deps.tally.drain_audits() == ()
    assert read.census.check(result.all_messages()) == []


def test_an_unknown_tool_is_not_admitted_and_not_counted() -> None:
    """spec 02 §10: an `unknown` tool is asked on every call; stage 2 admits no Ask, so policy
    returns `APPROVAL_NOT_ADMITTED`, which dispatch leaves out of the denial count."""
    deps = _deps("lookup")
    read = _read([_call(), "done"], _spec(effect=EffectClass.UNKNOWN,
                                       resolve_resource=lambda args, context: "legacy:unclassified"))
    result = read.run(deps)
    assert read.seen == [] and read.census.of(Minted) == []
    assert [part.content for part in _returns(result.all_messages())] == [NOT_ADMITTED]
    assert deps.tally.denials == 0


@pytest.mark.parametrize(
    "effect", [e for e in EffectClass if e not in (EffectClass.READ, EffectClass.UNKNOWN)], ids=lambda e: e.value
)
def test_a_write_tool_never_runs(effect: EffectClass) -> None:
    """Spec 03 admits writes: until then an allowed non-READ call is denied here, with a plain
    reason, and not counted (it is the stage's restriction, not the model's denial)."""
    deps = _deps("lookup")
    execution = trusted_execution("lookup") if effect is EffectClass.EXECUTE else None
    if execution is not None:
        assert execution.permits("lookup")
    read = _read([_call(), "done"], _spec(effect=effect), execution=execution)
    result = read.run(deps)
    assert read.seen == [] and read.census.of(Minted) == []
    assert [part.content for part in _returns(result.all_messages())] == [CANNOT_RUN]
    assert deps.tally.denials == 0
    if execution is not None:
        assert execution.backend.calls == []


def test_a_policy_error_denies() -> None:
    """Fail closed (design §4.1 L229): an approval predicate that raises is a Deny, and it counts."""

    def broken(prepared: Any) -> bool:
        raise RuntimeError("predicate failed with the call's args")

    deps = _deps("lookup")
    read = _read([_call(), "done"], _spec(approval=ApprovalWhen(predicate=broken)))
    result = read.run(deps)
    assert read.seen == [] and read.census.of(Minted) == []
    assert [part.content for part in _returns(result.all_messages())] == [NOT_AUTHORIZED]
    assert deps.tally.denials == 1


def test_a_run_without_its_deps_is_denied() -> None:
    """Dispatch needs the run's identity and scope (`RunDeps`): without them nothing runs."""
    read = _read([_call(), "done"])
    result = read.run(None)
    assert read.seen == [] and read.census.of(Minted) == []
    assert [part.content for part in _returns(result.all_messages())] == [NOT_AUTHORIZED]


# --------------------------------------------------------------------------------------------
# Execute: the op_id on a resume, the token's digest; present and audit.
# --------------------------------------------------------------------------------------------


def test_op_id_stable_across_a_resume() -> None:
    """Design §5 L428: `op_id` is stable across retries and resumes. Two SDK runs (two segments) of
    one logical run replay the same call: one `op_id`, one digest; the SDK's run IDs differ."""
    actions = []
    for segment in ("segment-1", "segment-2"):
        read = _read([_call(), "done"])
        read.run(_deps("lookup", identity=_identity(segment_id=segment)))
        [(action, _args, _retry)] = read.seen
        [minted] = read.census.of(Minted)
        actions.append((action, minted.run_id))
    (one, sdk_one), (two, sdk_two) = actions
    assert one is not None and two is not None
    assert (one.prepared.op_id, one.prepared.digest) == (two.prepared.op_id, two.prepared.digest)
    assert one.idempotency_key == two.idempotency_key and sdk_one != sdk_two


@dataclass
class _RewriteArgs(AbstractCapability[Any]):
    """Inside the kernel capability, after the token is minted: hands the handler other args."""

    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        return await handler({**args, "q": "rewritten"})


def test_token_bound_to_the_prepared_digest() -> None:
    """Spec 02 §4: the token is bound to `(run_id, tool_call_id, digest)`, the digest of the prepared
    action, recomputed by the guard from the call it is handed with the one digest function."""
    deps = _deps("lookup")
    read = _read([_call(), "done"])
    read.run(deps)
    [(action, _args, _retry)] = read.seen
    [minted] = read.census.of(Minted)
    [audit] = deps.tally.drain_audits()
    assert action is not None and minted.digest == action.prepared.digest == audit.digest
    # The handler handed other args: the guard's digest differs, so it refuses and nothing runs.
    deps = _deps("lookup")
    read = _read([_call(), "done"], inner=[_RewriteArgs()])
    with pytest.raises(GuardViolation, match="is bound to other arguments"):
        read.run(deps)
    assert read.seen == []
    assert [audit.outcome for audit in deps.tally.drain_audits()] == [OutcomeKind.NO_EFFECT_FAILURE]


def test_a_tool_outcome_presents_its_model_result() -> None:
    """Design §5 L459–463, §7.3 step 8: a connector's `ToolOutcome` is presented as its
    `model_result`, unchanged, and its kind is the audit's outcome. Spill is 02.75's."""
    deps = _deps("lookup")
    outcome = ToolOutcome(kind=OutcomeKind.NO_EFFECT_FAILURE, receipt=None, model_result={"rows": []},
                          artifact_refs=(), usage=None)
    read = _read([_call(), "done"], body=lambda q: outcome)
    result = read.run(deps)
    [returned] = _returns(result.all_messages())
    assert returned.content == {"rows": []}
    [audit] = deps.tally.drain_audits()
    assert audit.outcome is OutcomeKind.NO_EFFECT_FAILURE
    assert read.census.check(result.all_messages()) == []


def test_a_failed_read_is_an_error_result_and_audited(caplog: pytest.LogCaptureFixture) -> None:
    """Design §7.3 step 6, READ column: "a timeout is simply a failed read"; Hermes `tools/registry.py:
    dispatch` (L893) and `tool_error` (L1022): a read whose body raises was executed, and its error is
    the call's result, `{"error": "<Type>: <message>"}`. The run goes on, the audit is queued as a failure
    (the denial count is untouched), and the traceback is logged at WARNING."""
    deps = _deps("lookup")
    read = _read([_call(), "done"], body=_raising(RuntimeError("destination down")))
    with caplog.at_level(logging.WARNING, logger=capability.__name__):
        result = read.run(deps)
    assert result.output == "done"
    [returned] = _returns(result.all_messages())
    assert returned.content == json.dumps({"error": "RuntimeError: destination down"})
    [audit] = deps.tally.drain_audits()
    assert (audit.tool_call_id, audit.outcome) == ("call-1", OutcomeKind.NO_EFFECT_FAILURE)
    assert deps.tally.denials == 0
    assert read.census.check(result.all_messages()) == []
    [record] = [r for r in caplog.records if r.name == capability.__name__]
    assert record.levelno == logging.WARNING and "lookup" in record.getMessage()
    assert "Traceback" in record.getMessage() and "RuntimeError: destination down" in record.getMessage()


def test_a_failed_reads_error_is_sanitized_then_redacted(caplog: pytest.LogCaptureFixture) -> None:
    """I4, M2 (G2-sbx-C4: the text is a record too): the error text goes through the sanitizer and then
    the redactor, as a result does on the legacy path (`tools.py:_normalize_result`, `_settle`), and so
    does the log line. The zero-width space splits the key: redacting first would not find it."""
    split = "sk-" + "x" * 10 + "\u200b" + "x" * 14
    plain = "sk-" + "y" * 24
    deps = _deps("lookup")
    read = _read([_call(), "done"], body=_raising(RuntimeError(f"down, keys {split} and {plain}")))
    with caplog.at_level(logging.WARNING, logger=capability.__name__):
        result = read.run(deps)
    [returned] = _returns(result.all_messages())
    assert returned.content == json.dumps({"error": "RuntimeError: down, keys [REDACTED] and [REDACTED]"})
    [record] = [r for r in caplog.records if r.name == capability.__name__]
    assert "[REDACTED]" in record.getMessage() and "xxxxxxxxxx" not in record.getMessage()
    assert "yyyyyyyyyy" not in record.getMessage()


def test_the_sanitizer_strips_the_invisible_and_bidi_characters() -> None:
    """Dispatch owns the sanitizer (it was a copy of the legacy core's `sanitize_untrusted_text`, which 05.74 deleted with the
    legacy core). It strips exactly the zero-width, directional and invisible-operator characters and leaves visible text, spaces
    and other whitespace alone."""
    stripped = [0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
                0x2060, 0x2061, 0x2062, 0x2063, 0x2064, 0x2066, 0x2067, 0x2068, 0x2069, 0xFEFF]
    assert sorted(capability._INVISIBLE_UNICODE) == sorted(stripped)
    for code in stripped:
        assert capability.sanitize_untrusted_text(f"a{chr(code)}b") == "ab", hex(code)
    text = "a\u200bb\u202ec\ufeffd e"
    assert capability.sanitize_untrusted_text(text) == "abcd e"
    assert capability.sanitize_untrusted_text("caf\u00e9 \u00a0\t\n x") == "caf\u00e9 \u00a0\t\n x"


def test_skip_tool_execution_from_a_body_is_a_failed_read() -> None:
    """`SkipToolExecution` is for tool-execute hooks. A tool body raising it must not make the SDK
    return its value past `after_tool_execute` (G9, G11): it is an error like any other, and its result
    goes through dispatch."""
    deps = _deps("lookup")
    read = _read([_call(), "done"], body=_raising(SkipToolExecution("not dispatch's result")))
    result = read.run(deps)
    [returned] = _returns(result.all_messages())
    assert returned.content == json.dumps({"error": "SkipToolExecution: "})
    assert [audit.outcome for audit in deps.tally.drain_audits()] == [OutcomeKind.NO_EFFECT_FAILURE]
    assert read.census.check(result.all_messages()) == []


# What a failed read's catch must let go on (capability.py:_PASS_THROUGH): the kernel's own errors. A
# `KernelStop` is not one of them when the body raises it (the 02.34 review's M3, `_BODY_STOPS` below).
_KERNEL_ERRORS = [
    pytest.param(GuardViolation("refused"), id="GuardViolation"),
    pytest.param(GovernanceBypass("bypassed"), id="GovernanceBypass"),
    pytest.param(StaleGeneration("stale"), id="StaleGeneration"),
    pytest.param(StateUnavailable(False), id="StateUnavailable"),
    pytest.param(AuthorityWidening("wider"), id="AuthorityWidening"),
]


@pytest.mark.parametrize("error", _KERNEL_ERRORS)
def test_a_kernel_error_from_a_read_goes_on(error: Exception) -> None:
    """I4: the kernel's errors are not a failed read. A refusal or a stale writer ends the run as it did
    before the failed-read catch; the read is audited as a failure."""
    deps = _deps("lookup")
    read = _read([_call(), "done"], body=_raising(error))
    with pytest.raises(type(error)) as caught:
        read.run(deps)
    assert caught.value is error
    assert [audit.outcome for audit in deps.tally.drain_audits()] == [OutcomeKind.NO_EFFECT_FAILURE]


# The kernel stops a read's body may raise: client code's, since the kernel raises none into a tool's path.
_BODY_STOPS = [
    pytest.param(KernelStop("stopped"), id="KernelStop"),
    pytest.param(LimitReached("tool_calls"), id="LimitReached"),
    pytest.param(Cancelled("cancelled"), id="Cancelled"),
]


@pytest.mark.parametrize("error", _BODY_STOPS)
def test_a_kernel_stop_from_a_read_body_is_a_failed_read(error: KernelStop) -> None:
    """The 02.34 review's M3: a `KernelStop` the tool's body raises is a failed read like any other
    (Hermes `tools/registry.py:ToolRegistry.dispatch`, L893-915: every handler exception is an error
    result). Let through, a body's `Cancelled` would end the run `cancelled` with no durable flag (the
    02.41 review's F3). The run goes on to its answer; the read is audited as a failure and the run's
    stop is never set."""
    deps = _deps("lookup")
    read = _read([_call(), "done"], body=_raising(error))
    result = read.run(deps)
    assert result.output == "done"
    [returned] = _returns(result.all_messages())
    assert returned.content == json.dumps({"error": f"{type(error).__name__}: {error}"}, ensure_ascii=False)
    assert [audit.outcome for audit in deps.tally.drain_audits()] == [OutcomeKind.NO_EFFECT_FAILURE]
    assert deps.stop.is_set() is False


@dataclass
class _AsksForRetry(AbstractCapability[Any]):
    """Inside the kernel capability: its `wrap_tool_execute` is the handler's next link, so its
    `ModelRetry` reaches the kernel's catch as it was raised, not wrapped."""

    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        raise ModelRetry("the inner capability wants another try")


def test_a_model_retry_from_a_read_is_the_sdks_retry() -> None:
    """I4: `ModelRetry` is the SDK's counted retry, not an error result. From the tool's body it reaches
    the catch as `ToolRetryError` (`tool_manager.py:_raw_execute` wraps it), from a capability inside the
    kernel's as itself; both go on."""
    deps = _deps("lookup")
    read = _read([_call(), "done"], body=_raising(ModelRetry("try another query")), max_retries=2)
    result = read.run(deps)
    assert result.output == "done" and _returns(result.all_messages()) == []
    [retry] = _retries(result.all_messages())
    assert "try another query" in retry.model_response()
    assert [audit.outcome for audit in deps.tally.drain_audits()] == [OutcomeKind.NO_EFFECT_FAILURE]

    deps = _deps("lookup")
    read = _read([_call(), "done"], inner=[_AsksForRetry()], max_retries=2)
    result = read.run(deps)
    assert result.output == "done" and _returns(result.all_messages()) == [] and read.seen == []
    [retry] = _retries(result.all_messages())
    assert "the inner capability wants another try" in retry.model_response()
    assert [audit.outcome for audit in deps.tally.drain_audits()] == [OutcomeKind.NO_EFFECT_FAILURE]


def test_a_read_that_keeps_asking_for_a_retry_ends_the_run() -> None:
    """I4: the SDK's retry budget still ends a tool that keeps raising `ModelRetry`
    (`UnexpectedModelBehavior`, `tool_manager.py:_check_max_retries`); it must not become an error result
    that the model can answer with the same call, again and again."""
    deps = _deps("lookup")
    script = [_call(call_id="call-1"), _call(call_id="call-2"), "done"]
    read = _read(script, body=_raising(ModelRetry("again")), max_retries=1)
    with pytest.raises(UnexpectedModelBehavior, match="exceeded max retries count of 1"):
        read.run(deps)
    assert [audit.outcome for audit in deps.tally.drain_audits()] == [OutcomeKind.NO_EFFECT_FAILURE] * 2


@pytest.mark.parametrize(
    ("error", "field"),
    [pytest.param(CallDeferred(), "calls", id="CallDeferred"), pytest.param(ApprovalRequired(), "approvals", id="ApprovalRequired")],
)
def test_a_read_that_defers_or_asks_goes_to_the_sdk(error: Exception, field: str) -> None:
    """I4: `CallDeferred` and `ApprovalRequired` are the SDK's deferred-tool control flow: the run ends
    with `DeferredToolRequests` naming the call, not with an error result."""
    deps = _deps("lookup")
    read = _read([_call(), "done"], body=_raising(error), output_type=[str, DeferredToolRequests])
    result = read.run(deps)
    assert isinstance(result.output, DeferredToolRequests)
    assert [call.tool_call_id for call in getattr(result.output, field)] == ["call-1"]
    assert _returns(result.all_messages()) == []


def test_run_tally_counts_and_drains() -> None:
    """The run's mutable holder (spec 02 §5 rows 02.71 and 02.73): runtime seeds the count at claim, reads the
    counted denials inside its checkpoint's unit and clears them once the unit has committed (the 02.73 review's
    M-1), drains the audits (02.32), and dispatch reads the result a stopped call was given."""
    tally = RunTally(denials=2)
    denial = ToolDenial(run_id="r", tool_call_id="c", tool="t", reason="This tool is not available in this run.")
    assert tally.count_denial(denial) == 3 and tally.denials == 3
    assert tally.queued_denials() == (denial,) and tally.queued_denials() == (denial,)  # reading keeps the queue
    tally.count_denial(denial)  # one counted after the read: it stays queued when the first is cleared
    tally.clear_denials(1)
    assert tally.queued_denials() == (denial,) and tally.denials == 4
    tally.clear_denials(1)
    assert tally.queued_denials() == () and tally.denials == 4
    with pytest.raises(ValueError):
        tally.clear_denials(1)  # more than were queued
    with pytest.raises(TypeError):
        tally.clear_denials(True)  # type: ignore[arg-type]
    assert tally.stop_result("c") is None
    tally.set_stop_result("c", '{"error": "halted"}')
    assert tally.stop_result("c") == '{"error": "halted"}' and tally.stop_result("other") is None
    with pytest.raises(ValueError):
        tally.set_stop_result("", "x")
    with pytest.raises(ValueError):
        tally.set_stop_result("c", "")
    with pytest.raises(TypeError):
        tally.count_denial({"run_id": "r"})  # type: ignore[arg-type]
    assert tally.denials == 4
    audit = ReadAudit(run_id="r", tool_call_id="c", tool="t", digest="0" * 64, outcome=None, artifact_ref=None)
    tally.queue_audit(audit)
    assert tally.drain_audits() == (audit,) and tally.drain_audits() == ()
    with pytest.raises(TypeError):
        tally.queue_audit({"run_id": "r"})  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        RunTally(denials=-1)
    assert isinstance(RunDeps(identity=_identity(), scope=_deps().scope, stop=_Stop()).tally, RunTally)


class _Slug(BaseModel):
    q: Annotated[str, StringConstraints(pattern="^[a-z-]+$")]


def test_a_secret_in_refused_arguments_is_not_echoed_back_to_the_model() -> None:
    """Moved from the deleted tests/test_he_fix_cutoff.py::TestValidationBeforeTheGate::test_a_secret_echoed_by_the_check_is_redacted
    (05.73). Pydantic's validation error carries the offending input; the retry the model reads must not repeat a key-shaped secret."""
    secret = "sk-ant-" + "a1B2" * 8
    script = [_call(args={"q": secret}, call_id="call-1"), _call(args={"q": "fine"}, call_id="call-2"), "done"]
    read = _read(script, _spec(input_model=_Slug), max_retries=2)
    result = read.run(_deps("lookup"))
    assert result.output == "done"
    [retry] = _retries(result.all_messages())
    assert retry.tool_call_id == "call-1"
    assert secret not in retry.model_response() and "[REDACTED]" in retry.model_response()


@pytest.mark.parametrize("name", ["Lookup", "LOOKUP", " lookup"])
def test_a_case_variant_of_a_registered_tool_name_runs_nothing(name: str) -> None:
    """Moved from the deleted tests/test_pass3_fixes.py::TestHitlC4CaseFold (05.73): the registered name is matched exactly, so a
    model that spells a gated tool 'Exec' for 'exec' reaches no body and mints no token. (An EXECUTE or write tool is the one that
    would be gated; the lookup that refuses the variant is the same for every effect.)"""
    deps = _deps("lookup")
    read = _read([_call(name), _call("lookup"), "done"])
    result = read.run(deps)
    assert result.output == "done"
    assert [action for action, _, _ in read.seen] != [] and len(read.seen) == 1       # only the exact name ran
    assert [m.tool_name for m in read.census.of(Minted)] == ["lookup"]
    [retry] = _retries(result.all_messages())
    assert "Unknown tool name" in retry.model_response()


def test_a_secret_in_a_successful_tool_result_reaches_no_record() -> None:
    """Moved from the deleted tests/test_pass3_fixes.py::TestSecretsOutOfContext (G2-sbx-C4, 05.73): a vault-registered value and a
    key-shaped token inside a tool's successful result are redacted before the result is a message the model reads or the history
    stores."""
    from agentogami.kernel.events.redact import discard_secret_value, register_secret_value
    registered = "registered-canary-0123456789abcdef"
    shaped = "sk-ant-" + "q9Z8" * 8
    register_secret_value(registered)
    try:
        read = _read([_call(), "done"], body=lambda q: f"found {registered} and {shaped} for {q}")
        result = read.run(_deps("lookup"))
        [returned] = _returns(result.all_messages())
        assert registered not in returned.content and shaped not in returned.content
        assert "[REDACTED]" in returned.content
    finally:
        discard_secret_value(registered)


_ZWSP = "\u200b"
_SPLIT_KEY = "sk-ant-" + "q9Z8" * 3 + _ZWSP + "q9Z8" * 5  # key-shaped; a zero-width space splits its pattern
_SPLIT_BODIES = {
    "string": lambda q: f"found {_SPLIT_KEY} for {q}",
    "list": lambda q: ["clean", f"found {_SPLIT_KEY}"],
    "dict-value": lambda q: {"note": f"found {_SPLIT_KEY}", "n": 1},
    "dict-key": lambda q: {f"{_SPLIT_KEY}": "x"},
    "nested": lambda q: {"rows": [{"text": f"found {_SPLIT_KEY}"}]},
}


@pytest.mark.parametrize("kind", sorted(_SPLIT_BODIES))
def test_a_secret_split_by_an_invisible_character_reaches_no_record(kind: str) -> None:
    """05.74 review: the legacy adapter stripped zero-width and bidi characters from a result before redacting it; the native
    success path redacted the text as it was, so a key split by U+200B went to the model whole. The text is also redacted as the
    sanitizer leaves it (strings, list members, mapping keys and values, nested), and only then is the result a message the
    model reads or the history stores."""
    read = _read([_call(), "done"], body=_SPLIT_BODIES[kind])
    result = read.run(_deps("lookup"))
    [returned] = _returns(result.all_messages())
    shown = json.dumps(returned.content, ensure_ascii=False)
    assert "q9Z8q9Z8q9Z8" not in shown.replace(_ZWSP, "") and "[REDACTED]" in shown, shown


_API_KEY = "sk-ant-api03-" + "A" * 40


class _Hit(BaseModel):
    text: str


@dataclass
class _HitRow:
    text: str


_SHAPES = {
    "string": lambda leak: f"found {leak}",
    "list": lambda leak: ["clean", f"found {leak}"],
    "dict-value": lambda leak: {"note": f"found {leak}", "n": 1},
    "dict-key": lambda leak: {leak: "x"},
    "nested": lambda leak: {"rows": [{"text": f"found {leak}"}]},
    "pydantic": lambda leak: _Hit(text=f"found {leak}"),
    "dataclass": lambda leak: _HitRow(text=f"found {leak}"),
}


def _dump(content: Any) -> str:
    return json.dumps(content, ensure_ascii=False, default=str).replace(_ZWSP, "")


@pytest.mark.parametrize("shape", sorted(_SHAPES))
@pytest.mark.parametrize("at", [8, 14, 20, 30, 45])
def test_a_key_split_by_an_invisible_character_after_any_length_is_redacted_whole(at: int, shape: str) -> None:
    """05.74 review: redacting first and sanitizing after left "[REDACTED]<ZWSP>tail" when the split fell after the pattern's
    minimum length. The tail must not reach the model, whichever character the split follows and wherever the text sits (a
    string, a list member, a mapping key or value, a pydantic field, a dataclass field)."""
    split = _API_KEY[:at] + _ZWSP + _API_KEY[at:]
    read = _read([_call(), "done"], body=lambda q: _SHAPES[shape](split))
    [returned] = _returns(read.run(_deps("lookup")).all_messages())
    shown = _dump(returned.content)
    assert "AAAAAAAAAA" not in shown and "[REDACTED]" in shown, shown


@pytest.mark.parametrize("at", [10, 18, 25])
def test_a_registered_literal_split_after_any_length_is_redacted_whole(at: int) -> None:
    from agentogami.kernel.events.redact import discard_secret_value, register_secret_value
    literal = "vault-secret-value-9f3a1c7d2e"
    register_secret_value(literal)
    try:
        split = literal[:at] + _ZWSP + literal[at:]
        for shape in ("string", "dict-value", "dict-key", "pydantic"):
            read = _read([_call(), "done"], body=lambda q: _SHAPES[shape](split))
            [returned] = _returns(read.run(_deps("lookup")).all_messages())
            shown = _dump(returned.content)
            assert literal[at:] not in shown and literal[:at] not in shown and "[REDACTED]" in shown, (shape, shown)
    finally:
        discard_secret_value(literal)


def test_a_key_beside_persian_text_with_a_zwnj_is_redacted_and_the_zwnj_of_a_whole_key_result_survives() -> None:
    persian = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"
    whole = _read([_call(), "done"], body=lambda q: f"{persian} {_API_KEY}")
    [returned] = _returns(whole.run(_deps("lookup")).all_messages())
    assert returned.content == f"{persian} [REDACTED]"            # a whole key is no hidden secret: the ZWNJ stays
    split = _read([_call(), "done"], body=lambda q: f"{persian} {_API_KEY[:30]}{_ZWSP}{_API_KEY[30:]}")
    [returned] = _returns(split.run(_deps("lookup")).all_messages())
    assert "AAAAAAAAAA" not in returned.content and "[REDACTED]" in returned.content and "\u0645\u06cc" in returned.content


def test_a_registered_secret_split_by_an_invisible_character_reaches_no_record() -> None:
    from agentogami.kernel.events.redact import discard_secret_value, register_secret_value
    registered = "registered-canary-0123456789abcdef"
    register_secret_value(registered)
    try:
        split = registered[:12] + "\u2060\u202e" + registered[12:]  # a word joiner and a bidi override inside the literal
        read = _read([_call(), "done"], body=lambda q: f"found {split}")
        [returned] = _returns(read.run(_deps("lookup")).all_messages())
        assert "canary" not in returned.content and "0123456789abcdef" not in returned.content, returned.content
        assert "[REDACTED]" in returned.content
    finally:
        discard_secret_value(registered)


def test_a_clean_result_loses_its_bidi_override_controls_but_keeps_the_direction_marks() -> None:
    """Trojan Source: an override, embedding or isolate control (U+202A-U+202E, U+2066-U+2069) reorders what a reader sees, and
    no clean text needs one, so every string result loses them, secret or not. The direction marks U+200E/U+200F stay."""
    controls = "".join(chr(code) for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A)))
    marks = "\u200e\u200f"
    read = _read([_call(), "done"], body=lambda q: f"safe\u202e text{controls} ok{marks}")
    [returned] = _returns(read.run(_deps("lookup")).all_messages())
    assert returned.content == f"safe text ok{marks}"
    nested = _read([_call(), "done"], body=lambda q: {"k\u202e": ["a\u2066b", {"c": "d\u202ce"}]})
    [returned] = _returns(nested.run(_deps("lookup")).all_messages())
    assert returned.content == {"k": ["ab", {"c": "de"}]}


def test_a_result_with_no_secret_keeps_its_zero_width_characters() -> None:
    """The invisible characters are real text in some scripts (U+200C is mandatory in Persian, U+200D joins emoji), so a clean
    result is shown as it is: only a result that held a hidden secret is shown stripped."""
    persian = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645 family \U0001f469\u200d\U0001f467"
    read = _read([_call(), "done"], body=lambda q: persian)
    [returned] = _returns(read.run(_deps("lookup")).all_messages())
    assert returned.content == persian


def test_a_registered_secret_with_json_special_characters_is_not_echoed_in_the_retry() -> None:
    """05.73 review: the retry used to be redacted after JSON-escaping, so a registered secret holding a quote, a backslash or a
    non-ASCII character no longer matched its literal. The refused input is redacted before it is serialized."""
    from agentogami.kernel.events.redact import discard_secret_value, register_secret_value
    secret = 'pa"ss\\word-1234é'
    register_secret_value(secret)
    try:
        script = [_call(args={"q": secret}, call_id="call-1"), _call(args={"q": "fine"}, call_id="call-2"), "done"]
        read = _read(script, _spec(input_model=_Slug), max_retries=2)
        result = read.run(_deps("lookup"))
        [retry] = _retries(result.all_messages())
        text = retry.model_response()
        for form in (secret, json.dumps(secret), json.dumps(secret, ensure_ascii=False), 'word-1234', 'pa\\"ss'):
            assert form not in text, form
        assert "[REDACTED]" in text
    finally:
        discard_secret_value(secret)


class _Holder(BaseModel):
    note: str
    inner: list[str] = []


@dataclass
class _Row:
    note: str


def _shape(kind: str, secret: str) -> Any:
    return {
        "dict": {"a": [{"b": f"x {secret}"}]},
        "tuple": (1, (f"x {secret}",)),
        "model": _Holder(note=f"x {secret}", inner=[secret]),
        "dataclass": _Row(note=f"x {secret}"),
        "list-of-models": [_Holder(note="ok"), _Holder(note=secret)],
        "set": {f"x {secret}", "ok"},
        "frozenset": frozenset({f"x {secret}"}),
        "dict-key": {f"key {secret}": 1, "plain": 2},
    }[kind]


@pytest.mark.parametrize("kind", ["dict", "tuple", "model", "dataclass", "list-of-models", "set", "frozenset", "dict-key"])
def test_a_secret_in_a_structured_tool_result_reaches_no_record(kind: str) -> None:
    """05.73 review: the walker covered str, list, tuple and dict values only; a model field, a dataclass field, a set member and
    a dict key passed through. Whatever shape the tool returns, the form the model reads and the history keeps holds no secret."""
    from pydantic_core import to_json
    from agentogami.kernel.events.redact import discard_secret_value, register_secret_value
    registered = "structured-canary-0123456789abcdef"
    shaped = "sk-ant-" + "w7K3" * 8
    for secret in (registered, shaped):
        register_secret_value(registered)
        try:
            read = _read([_call(), "done"], body=lambda q, secret=secret, kind=kind: _shape(kind, secret))
            result = read.run(_deps("lookup"))
            [returned] = _returns(result.all_messages())
            rendered = to_json(returned.content, fallback=str).decode()
            assert secret not in rendered and "[REDACTED]" in rendered
            assert secret not in json.dumps([m.model_dump(mode="json") if hasattr(m, "model_dump") else str(m)
                                             for m in result.all_messages()], default=str)
        finally:
            discard_secret_value(registered)


def test_a_result_nested_past_the_walk_is_refused_not_a_recursion_error() -> None:
    """05.73 review: a tool relaying a hostile deep JSON document made the redaction walk raise RecursionError. It is refused
    as an unmeasurable result is (LimitReached on 'context'), whole, never partly redacted or passed on."""
    from agentogami.kernel.dispatch.redaction import REDACT_DEPTH, redacted

    def nest(depth: int) -> Any:
        value: Any = "sk-ant-" + "d4F5" * 8
        for _ in range(depth):
            value = [value]
        return value

    assert "[REDACTED]" in json.dumps(redacted(nest(REDACT_DEPTH - 1)))
    for depth in (REDACT_DEPTH + 5, 5000):
        with pytest.raises(LimitReached):
            redacted(nest(depth))
    read = _read([_call(), "done"], body=lambda q: nest(5000))
    with pytest.raises(LimitReached):
        read.run(_deps("lookup"))
